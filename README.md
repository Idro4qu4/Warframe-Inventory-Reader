# Warframe Inventory Reader

A desktop app that OCRs your Warframe inventory, matches items against the
Warframe.market tradeable items list, and shows live Platinum prices —
with item icons, full-set detection, themes, and manual item lookup.

## Features

- **Screen OCR scanning** — captures a configurable region of your screen and
  reads item names with EasyOCR (GPU-accelerated when available)
- **Live prices** — queries Warframe.market API v2 for lowest in-game sell
  prices, top buys, and supply/demand ratio
- **Full-set detection** — recognizes when all parts of a Prime set are owned
- **Items tab** — card list with icons, prices, search filter, add-by-name,
  and per-item remove (persisted to `raw_inventory.json`)
- **Themes** — Light / Dark / Warframe, persisted in `settings.json`
- **Calibratable scan region** — drag a rectangle over your inventory grid so
  the tool works at any resolution or UI scale
- **Pause/Resume** — pause OCR capture without stopping the scan

## Requirements

- Windows
- Python 3.10+
- NVIDIA GPU + CUDA driver (optional — see GPU install below for a large OCR
  speedup; CPU mode works everywhere)

## Installation

Pick the torch build that matches your hardware — **install torch FIRST**,
before the other dependencies, or pip will keep whichever torch is already
present.

**GPU (NVIDIA + CUDA driver — recommended, much faster OCR):**

```
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu132
pip install -r requirements.txt -r requirements-gpu.txt
```

If `cu132` wheels fail on your driver, try `cu124` or `cu126` in the same
URL. Requires driver ~528 or newer.

**CPU (no NVIDIA GPU, or you want the smallest install):**

```
pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt -r requirements-cpu.txt
```

Then run the app by opening the bat file accordingly to your GPU/CPU set up


The first scan downloads the OCR recognition models (~100 MB) — later runs
reuse them.

## Usage

1. Launch Warframe and open your **Inventory**.
2. In the app, click **Start Reading**.
3. Press **F8** to begin OCR scanning, then scroll through your inventory
   slowly. Press **F8** again to pause capture.
4. Press **Stop Reading** when done — the app then checks for complete sets
   and fetches live prices.
5. View results in the **Items** tab (icons, prices, search, add/remove).

### Settings tab

- **Theme** — Light / Dark / Warframe.
- **OCR Device** — `auto` (GPU if CUDA torch is installed, else CPU), `gpu`,
  or `cpu`. `gpu` on a machine without CUDA torch falls back to CPU.
  Applies on the next scan.
- **Scan Region** — click **Calibrate**, then drag a rectangle over the
  inventory grid on screen (Esc or right-click cancels). The region is saved
  to `settings.json`. **Reset** restores the built-in default.

### Adding items manually

Type an item name in the Items tab and press Enter/Add — the app fuzzy-matches
it against the tradeable items list, fetches the live price, and saves it to
`raw_inventory.json`.

## Portable build (no Python install required)

`build_portable.py` produces a self-contained bundle with the Python
embeddable distro + CPU torch + all dependencies — users just unzip and
double-click a launcher:

```
python build_portable.py --variant cpu   # ~0.35 GB zip (the release asset)
python build_portable.py --variant gpu   # ~2.3 GB zip (optional, local use)
python build_portable.py --variant all
```

Output lands in `dist/`. **For releases, publish
`dist/WarframeInventoryReader-win64.zip`**

- `run.bat` — CPU mode, works immediately (slower OCR)
- `run_gpu.bat` — for NVIDIA GPUs: detects missing CUDA torch, downloads it
  once via the bundle's own pip (~3 GB, persists in the bundle), then
  launches. Falls back to CPU mode if the install fails.

Each bundle contains `python/` (embedded interpreter + packages), the app
source, and the launchers. `pythonw.exe` is used so no console window
appears; `run_gpu.bat` keeps a console visible during the one-time download.

Notes:

- `settings.json` / `raw_inventory.json` are created next to the launchers,
  so unzip to a writable folder (e.g. Documents), not Program Files.
- First scan downloads ~100 MB of OCR models to `%USERPROFILE%\.EasyOCR`.
- Rebuilds reuse the cached Python embed zip in `.build_cache/`.

### Self-updates

The app checks GitHub Releases on startup (and via **Settings → Check for
Updates**) and can download + apply new versions in place — only the `.py`
files are replaced, then it offers a restart. Releases that change
dependencies should say so in the release notes (full re-download needed).

## Files

| File | Purpose |
|---|---|
| `program_window.py` | tkinter GUI (Scanner / Items / Settings tabs) |
| `scan_inventory.py` | OCR capture, item matching, Warframe.market API |
| `build_portable.py` | builds the self-contained `dist/` bundles |
| `updater.py` | self-update check/apply; bump `APP_VERSION` per release |
| `requirements*.txt` | CPU/GPU dependency sets |
| `raw_inventory.json` | persisted item list with prices and icon paths |
| `settings.json` | theme, OCR device, calibrated scan region |

## Notes

- Warframe.market rate limits (~3 requests/sec) are respected automatically;
  large inventories take a bit to price.
- The F8 hotkey is global — it toggles scanning even when the app isn't
  focused.
- Calibration covers the primary monitor only.

This is a fan tool, not affiliated with Digital Extremes, nor with the developers of Warframe Market.
