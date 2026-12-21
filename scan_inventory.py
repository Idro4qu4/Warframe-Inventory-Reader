"""Warframe Inventory Reader - backend scanner and Warframe.market client.

Pipeline: OCR the inventory region -> fuzzy-match item names against the
tradeable items list -> detect complete Prime sets -> fetch live prices ->
persist results to raw_inventory.json.

Can be used standalone (python scan_inventory.py) or driven by
program_window.py, which passes threading.Events for stop/pause control and
a log_callback to stream output into the GUI.
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from rapidfuzz import fuzz, process

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_URL = "https://api.warframe.market/v2"
HEADERS = {
    "Platform": "pc",
    "Language": "en",
    "User-Agent": "WarframeInventoryScanner/1.0",
    "Crossplay": "true"
}

# Item icons are static assets on the main site, not the API - and they
# reject non-browser user agents with a 403.
ICON_BASE_URL = "https://warframe.market/static/assets/"
ICON_HEADERS = {"User-Agent": "Mozilla/5.0"}

RESULTS_PATH = "raw_inventory.json"
SET_CACHE_PATH = "set_cache.json"  # persisted Prime-set -> parts lookup

# Fallback scan box (used when no custom region is calibrated in the GUI)
DEFAULT_REGION = {
    "top": 352,
    "left": 73,
    "width": 1424,
    "height": 603
}

# Warframe.market allows ~3 requests/second
RATE_LIMIT_SLEEP = 0.35


# ---------------------------------------------------------------------------
# Cached resources (created once per process, reused across runs)
# ---------------------------------------------------------------------------

_reader = None
_reader_device = None
_catalog_cache = None
_set_cache = None


def _load_set_cache():
    """Load the persisted set-slug -> required-parts cache."""
    global _set_cache
    if _set_cache is None:
        try:
            with open(SET_CACHE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            _set_cache = data if isinstance(data, dict) else {}
        except Exception:
            _set_cache = {}
    return _set_cache


def _save_set_cache():
    """Write the set-parts cache back to disk."""
    try:
        with open(SET_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(_set_cache, f, indent=2)
    except Exception:
        pass


def _resolve_gpu_flag(device):
    """Map an ocr_device choice ('auto'/'gpu'/'cpu') to easyocr's gpu flag."""
    if device == "cpu":
        return False
    if device == "gpu":
        return True
    # auto: use CUDA if the installed torch supports it
    try:
        import torch
        return torch.cuda.is_available()
    except Exception:
        return False


def _get_reader(device="auto"):
    """Return a cached easyocr.Reader for the given device, creating it on first use."""
    global _reader, _reader_device
    if _reader is None or _reader_device != device:
        import easyocr
        _reader = easyocr.Reader(['en'], gpu=_resolve_gpu_flag(device))
        _reader_device = device
    return _reader


def _get_catalog():
    """Fetch (and cache for the session) the tradeable items list."""
    global _catalog_cache
    if _catalog_cache is None:
        resp = requests.get(f"{BASE_URL}/items", headers=HEADERS)
        resp.raise_for_status()
        _catalog_cache = resp.json().get("data", [])
    return _catalog_cache


# ---------------------------------------------------------------------------
# Warframe.market API helpers
# ---------------------------------------------------------------------------

def _fetch_orders(slug):
    """GET the live order list for an item slug."""
    r = requests.get(f"{BASE_URL}/orders/item/{slug}", headers=HEADERS)
    r.raise_for_status()
    return r.json().get("data", [])


def _in_game_order_stats(orders):
    """Split an order list into (sell_prices, buy_prices) from in-game users."""
    live_sells = [
        o["platinum"] for o in orders
        if o["type"] == "sell" and o["user"]["status"] == "ingame"
    ]
    live_buys = [
        o["platinum"] for o in orders
        if o["type"] == "buy" and o["user"]["status"] == "ingame"
    ]
    return live_sells, live_buys


def _set_required_parts(set_slug, log):
    """Return the part slugs required by a set, using a persistent cache.

    Set compositions are static game data, so once fetched they are stored in
    set_cache.json and never requested again. Returns [] on failure (not
    cached, so it retries next run).
    """
    cache = _load_set_cache()
    if set_slug in cache:
        return cache[set_slug]

    try:
        set_url = f"{BASE_URL}/item/{set_slug}/set"
        r = requests.get(set_url, headers=HEADERS)
        time.sleep(RATE_LIMIT_SLEEP)
        if r.status_code == 200:
            set_items = r.json().get("data", {}).get("items", [])
            parts = [item["slug"] for item in set_items if item["slug"] != set_slug]
            if parts:
                cache[set_slug] = parts
                _save_set_cache()
            return parts
    except Exception as e:
        log(f"Error verifying set {set_slug}: {e}")
    return []


def _price_stats(live_sells, live_buys):
    """Price fields shared by _price_entry and refresh_item_price."""
    return {
        "lowest_plat": min(live_sells) if live_sells else 0,
        "highest_buy": max(live_buys) if live_buys else 0,
        "online_sellers": len(live_sells),
        "supply_and_demand_ratio": len(live_sells) - len(live_buys),
        "last_updated": time.strftime("%Y-%m-%d %H:%M"),
    }


def _price_entry(display_name, slug, thumb, live_sells, live_buys):
    """Build a result dict from in-game order stats."""
    return {
        "item": display_name,
        "slug": slug,
        "is_full_set": slug.endswith("_set"),
        "thumb": thumb,
        **_price_stats(live_sells, live_buys),
    }


def _log_price_summary(results, log):
    """Sort results by price, save to raw_inventory.json, and print a summary."""
    results.sort(key=lambda x: x["lowest_plat"], reverse=True)

    with open(RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    log("\n--- SORTED PRICE SUMMARY (HIGHEST TO LOWEST) ---")
    for entry in results:
        log(
            f"{entry['item']:<38} : {entry['lowest_plat']:>4} P "
            f"(sellers: {entry['online_sellers']}, top buy: {entry['highest_buy']} P, "
            f"supply ratio: {entry['supply_and_demand_ratio']})"
        )
    return results


def _make_logger(log_callback):
    """Return a log() that prints and optionally forwards to a callback."""
    def log(msg=""):
        print(msg)
        if log_callback:
            try:
                log_callback(msg)
            except Exception:
                pass
    return log


# ---------------------------------------------------------------------------
# Core scanning pipeline
# ---------------------------------------------------------------------------

def run_scan(stop_event=None, log_callback=None, region=None, pause_event=None,
             ocr_device="auto"):
    """Run the inventory scanner.

    Args:
        stop_event: optional threading.Event; when set, the scan loop exits.
        log_callback: optional callable invoked with each log line.
        region: optional dict with top/left/width/height for the screen crop;
               defaults to DEFAULT_REGION.
        pause_event: optional threading.Event; while set, OCR capture pauses.
        ocr_device: 'auto', 'gpu', or 'cpu' - selects the easyocr device.

    Returns:
        list of priced result dicts (also saved to raw_inventory.json).
    """
    log = _make_logger(log_callback)

    def is_stopped():
        return stop_event is not None and stop_event.is_set()

    # Heavy imports are deferred so the GUI starts quickly
    import mss
    import numpy as np
    import keyboard

    # 1. Fetch official tradeable item list from Warframe.market API v2
    log("Fetching official item list from Warframe.market...")

    market_data = _get_catalog()

    # Map lowercase item names -> (slug, official_name) and slug -> lookups
    item_lookup = {}
    slug_to_name = {}
    slug_to_thumb = {}
    for item in market_data:
        name = item["i18n"]["en"]["name"]
        slug = item["slug"]
        item_lookup[name.lower()] = (slug, name)
        slug_to_name[slug] = name
        slug_to_thumb[slug] = item["i18n"]["en"].get("thumb", "")

    official_names = list(item_lookup.keys())
    log(f"Loaded {len(official_names)} tradeable items.")

    # 2. Initialize OCR reader (cached between runs, per device)
    log(f"Initializing OCR reader ({ocr_device})...")
    reader = _get_reader(ocr_device)

    # 3. Screen crop box (custom-calibrated or default)
    INVENTORY_REGION = region or DEFAULT_REGION

    scanning = False
    found_items = {}  # Stores {official_name: slug}

    def toggle_scan():
        nonlocal scanning
        if is_stopped():
            return
        scanning = not scanning
        state = "ACTIVE (Scanning...)" if scanning else "PAUSED"
        log(f"\n>>> Scanner {state} <<<\n")

    keyboard.add_hotkey("F8", toggle_scan)

    log("\n-- READY --")
    log("1. Switch to Warframe and open your Inventory.")
    log("2. Press F8 to START scanning, then scroll down slowly.")
    log("3. Press F8 again to PAUSE before Alt-Tabbing out.\n")

    try:
        with mss.mss() as sct:
            while not is_stopped():
                if not scanning:
                    time.sleep(0.2)
                    continue

                if pause_event is not None and pause_event.is_set():
                    time.sleep(0.3)
                    continue

                # Grab screen and drop the 4th alpha channel (BGRA -> BGR)
                raw_img = np.array(sct.grab(INVENTORY_REGION))
                screenshot = raw_img[:, :, :3]

                # Read all text inside the grid
                results = reader.readtext(screenshot, detail=0, paragraph=True)

                for text in results:
                    clean_text = text.strip().replace("'", "").replace("|", "").replace("]", "").replace("[", "")
                    if len(clean_text) <= 4 or clean_text.isdigit():
                        continue

                    query = clean_text.lower()
                    words = query.split()

                    # 1. Ignore cut-off top lines like "Caliban Prime" or single orphan words
                    if len(words) < 2 or (len(words) == 2 and words[1] == "prime"):
                        continue

                    # 2. Fuzzy match against official tradeable items
                    match = process.extractOne(query, official_names, scorer=fuzz.ratio)
                    if match and match[1] >= 84:
                        matched_key, score, _ = match

                        # 3. Block false "Set" matches unless OCR actually read the word "set"
                        if matched_key.endswith(" set") and "set" not in words:
                            continue

                        # 4. Ensure the first word (Warframe/Weapon name) actually matches
                        if fuzz.ratio(words[0], matched_key.split()[0]) < 75:
                            continue

                        slug, official_name = item_lookup[matched_key]
                        if official_name not in found_items:
                            found_items[official_name] = slug
                            log(f"[+] Captured: {official_name} (OCR: '{clean_text}' | {int(score)}%)")

                time.sleep(0.4)

    except KeyboardInterrupt:
        pass

    if is_stopped():
        log("\n>>> Stopped by user. Checking for complete sets "
            f"among {len(found_items)} items...\n")
    else:
        log(f"\nScanning stopped. Checking for complete sets among {len(found_items)} items...\n")

    # 4. Check if any scanned parts form a complete tradeable set
    owned_slugs = set(found_items.values())
    candidate_set_slugs = set()

    for slug in owned_slugs:
        if "_prime_" in slug and not slug.endswith("_set"):
            base_prime = slug.split("_prime_")[0] + "_prime_set"
            if base_prime in slug_to_name:
                candidate_set_slugs.add(base_prime)

    items_to_price = dict(found_items)  # Copy scanned individual parts

    for set_slug in sorted(candidate_set_slugs):
        required_parts = _set_required_parts(set_slug, log)
        # Verify you own every single part in the set
        if required_parts and all(part in owned_slugs for part in required_parts):
            set_name = slug_to_name[set_slug]
            items_to_price[f"[FULL SET] {set_name}"] = set_slug
            log(f"[★] Complete set detected: {set_name} ({len(required_parts)} parts)")

    log(f"\nFetching live Warframe.market prices for {len(items_to_price)} items & sets...\n")

    # 5. Query lowest live online sell prices via API v2
    results_with_prices = []

    for display_name, slug in items_to_price.items():
        try:
            live_sells, live_buys = _in_game_order_stats(_fetch_orders(slug))

            if live_sells:
                results_with_prices.append(_price_entry(
                    display_name, slug,
                    slug_to_thumb.get(slug, ""),
                    live_sells, live_buys
                ))
            else:
                log(f"{display_name:<38} : No in-game sellers online")

            # Respect Warframe.market rate limit (3 requests/sec max)
            time.sleep(RATE_LIMIT_SLEEP)

        except Exception as e:
            log(f"Error checking {display_name}: {e}")

    _log_price_summary(results_with_prices, log)
    log(f"\nSaved {len(results_with_prices)} sorted items & sets to {RESULTS_PATH}!")
    return results_with_prices


# ---------------------------------------------------------------------------
# Saved inventory (raw_inventory.json)
# ---------------------------------------------------------------------------

def fetch_saved_items(log_callback=None):
    """Re-fetch live prices for items saved in raw_inventory.json.

    Args:
        log_callback: optional callable invoked with each log line.

    Returns:
        list of priced result dicts (also overwrites raw_inventory.json).
    """
    log = _make_logger(log_callback)

    try:
        with open(RESULTS_PATH, "r", encoding="utf-8") as f:
            saved_items = json.load(f)
    except Exception:
        saved_items = []

    if not saved_items:
        log("raw_inventory.json is empty - nothing to fetch.")
        return []

    log(f"Fetching live prices for {len(saved_items)} saved items...\n")

    # Build slug -> icon thumb lookup from the items endpoint
    slug_to_thumb = {}
    try:
        for it in _get_catalog():
            slug_to_thumb[it["slug"]] = it["i18n"]["en"].get("thumb", "")
    except Exception as e:
        log(f"Warning: could not fetch item icons list ({e})")

    results_with_prices = []
    for item in saved_items:
        slug = item["slug"]
        display_name = item.get("item", slug)
        try:
            live_sells, live_buys = _in_game_order_stats(_fetch_orders(slug))

            if live_sells:
                results_with_prices.append(_price_entry(
                    display_name, slug,
                    slug_to_thumb.get(slug, ""),
                    live_sells, live_buys
                ))
            else:
                log(f"{display_name:<38} : No in-game sellers online")

            # Respect Warframe.market rate limit (3 requests/sec max)
            time.sleep(RATE_LIMIT_SLEEP)

        except Exception as e:
            log(f"Error fetching {slug}: {e}")

    results_with_prices = _log_price_summary(results_with_prices, log)
    log(f"\nSaved {len(results_with_prices)} sorted items to {RESULTS_PATH}!")
    return results_with_prices


def add_item_by_name(name, log_callback=None):
    """Look up an item by name, fetch its live price, and save it.

    Args:
        name: item name as typed by the user.
        log_callback: optional callable invoked with each log line.

    Returns:
        (entry, None) on success, or (None, error_message) on failure.
        entry is a result dict like those produced by run_scan.
    """
    log = _make_logger(log_callback)

    name = name.strip()
    if not name:
        return None, "Item name cannot be empty."

    log(f"Looking up '{name}' on Warframe.market...")

    candidates = []
    for it in _get_catalog():
        i18n = it.get("i18n", {}).get("en", {})
        candidates.append({
            "name": i18n.get("name", ""),
            "slug": it["slug"],
            "thumb": i18n.get("thumb", "")
        })

    names = [c["name"].lower() for c in candidates]
    match = process.extractOne(name.lower(), names, scorer=fuzz.token_sort_ratio)
    if not match or match[1] < 70:
        return None, f"No matching item found for '{name}'."

    matched_name, score, _ = match
    item = next(c for c in candidates if c["name"].lower() == matched_name)
    log(f"Matched '{item['name']}' ({int(score)}%)")

    slug = item["slug"]
    log(f"Fetching live price for {item['name']}...")

    try:
        orders = _fetch_orders(slug)
    except Exception as e:
        return None, f"Failed to fetch price for '{item['name']}': {e}"

    live_sells, live_buys = _in_game_order_stats(orders)
    entry = _price_entry(item["name"], slug, item["thumb"], live_sells, live_buys)

    # Update raw_inventory.json: replace same slug, keep sorted
    try:
        with open(RESULTS_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except Exception:
        saved = []

    saved = [e for e in saved if e.get("slug") != slug]
    saved.append(entry)
    saved.sort(key=lambda x: x.get("lowest_plat", 0), reverse=True)

    with open(RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump(saved, f, indent=2)

    if live_sells:
        log(f"{entry['item']:<38} : {entry['lowest_plat']:>4} P "
            f"(sellers: {entry['online_sellers']}, top buy: {entry['highest_buy']} P, "
            f"supply ratio: {entry['supply_and_demand_ratio']})")
    else:
        log(f"{entry['item']:<38} : No in-game sellers online (saved with 0 P)")

    log(f"Saved '{entry['item']}' to {RESULTS_PATH}")
    return entry, None


def load_saved_items():
    """Read raw_inventory.json, backfilling missing icon thumbs.

    Returns:
        list of saved result dicts (empty list if file missing/invalid).
    """
    try:
        with open(RESULTS_PATH, "r", encoding="utf-8") as f:
            items = json.load(f)
    except Exception:
        return []

    if not isinstance(items, list):
        return []

    # Older saves may lack "thumb" - look them up once from the items API
    if any(not e.get("thumb") for e in items):
        try:
            thumb_by_slug = {
                it["slug"]: it["i18n"]["en"].get("thumb", "")
                for it in _get_catalog()
            }
            for e in items:
                if not e.get("thumb"):
                    e["thumb"] = thumb_by_slug.get(e.get("slug", ""), "")
        except Exception:
            pass

    return items


def refresh_item_price(slug):
    """Re-fetch live prices for one saved item and update raw_inventory.json.

    Returns:
        the updated entry dict, or None if the slug isn't saved or the
        price fetch fails.
    """
    try:
        with open(RESULTS_PATH, "r", encoding="utf-8") as f:
            items = json.load(f)
    except Exception:
        return None
    if not isinstance(items, list):
        return None

    entry = next((e for e in items if e.get("slug") == slug), None)
    if entry is None:
        return None

    try:
        live_sells, live_buys = _in_game_order_stats(_fetch_orders(slug))
    except Exception:
        return None

    entry.update(_price_stats(live_sells, live_buys))

    with open(RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)

    return entry


def remove_saved_item(slug):
    """Remove an item from raw_inventory.json by slug. Returns True if removed."""
    try:
        with open(RESULTS_PATH, "r", encoding="utf-8") as f:
            items = json.load(f)
    except Exception:
        return False

    if not isinstance(items, list):
        return False

    kept = [e for e in items if e.get("slug") != slug]
    if len(kept) == len(items):
        return False

    with open(RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump(kept, f, indent=2)
    return True


# ---------------------------------------------------------------------------
# Item icons
# ---------------------------------------------------------------------------

def fetch_item_icons(results, icons=None):
    """Download item icons from Warframe.market static assets.

    Args:
        results: list of result dicts containing a "thumb" path.
        icons: optional dict of slug -> PNG bytes to reuse; missing
               slugs are downloaded and added to it.

    Returns:
        dict mapping slug -> PNG image bytes (None marks failed/missing).
    """
    if icons is None:
        icons = {}

    missing = []
    for entry in results:
        slug = entry.get("slug")
        if not slug or slug in icons:
            continue
        thumb = entry.get("thumb")
        if not thumb:
            icons[slug] = None  # no icon exists - don't retry
            continue
        missing.append((slug, thumb))

    if missing:
        def fetch_one(slug_thumb):
            slug, thumb = slug_thumb
            try:
                r = requests.get(
                    ICON_BASE_URL + thumb,
                    headers=ICON_HEADERS,
                    timeout=10
                )
                return slug, r.content if r.status_code == 200 and r.content else None
            except Exception:
                return slug, None

        # Parallel downloads; failures are cached as None so they aren't retried
        with ThreadPoolExecutor(max_workers=8) as ex:
            for slug, data in ex.map(fetch_one, missing):
                icons[slug] = data

    return icons


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    """Run the scanner in the terminal (Ctrl+C to stop)."""
    run_scan()


if __name__ == "__main__":
    main()
