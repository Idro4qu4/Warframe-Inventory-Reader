"""Self-update support: check GitHub releases and apply new versions.

The portable bundle ships loose .py files, so an update is just: download
the release zip, extract it, and copy the app files over the bundle. Python
only reads .py files at import time, so they can be replaced while the app
is running - a restart is all that's needed to apply.

Dependency changes (new pip packages, different torch) are NOT handled here;
releases that need them should note it in the release body and users can
re-download the full bundle manually.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

APP_VERSION = "1.2.0"
REPO = "Idro4qu4-20/Warframe-Inventory-Reader"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases/latest"

# Files copied from the downloaded bundle into the running bundle.
# python/ (the interpreter + site-packages) is intentionally excluded.
UPDATE_FILES = [
    "program_window.py",
    "scan_inventory.py",
    "updater.py",
    "run.bat",
    "run_gpu.bat",
    "README.txt",
    "icon.png",
]

USER_AGENT = {"User-Agent": "WarframeInventoryReader-Updater"}


def _parse_version(tag):
    """'v1.2.3' -> (1, 2, 3); returns None if unparseable."""
    try:
        return tuple(int(p) for p in tag.lstrip("vV").split("."))
    except (ValueError, AttributeError):
        return None


def is_newer(latest_tag, current=APP_VERSION):
    """True if latest_tag is a strictly newer version than current."""
    latest = _parse_version(latest_tag)
    cur = _parse_version(current)
    if latest is None or cur is None:
        return False
    return latest > cur


def check_latest(timeout=15):
    """Query the latest GitHub release.

    Returns dict with tag/name/body/asset_url, or None on any failure.
    """
    try:
        req = urllib.request.Request(RELEASES_API, headers=USER_AGENT)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    asset_url = None
    for asset in data.get("assets", []):
        if asset.get("name", "").lower().endswith(".zip"):
            asset_url = asset.get("browser_download_url")
            break

    return {
        "tag": data.get("tag_name", ""),
        "name": data.get("name") or data.get("tag_name", ""),
        "body": data.get("body") or "",
        "asset_url": asset_url,
        "url": data.get("html_url", ""),
    }


def download_asset(url, dest: Path, progress_cb=None):
    """Download url to dest, calling progress_cb(fraction) periodically."""
    req = urllib.request.Request(url, headers=USER_AGENT)
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        chunk = 1024 * 256
        while True:
            data = resp.read(chunk)
            if not data:
                break
            f.write(data)
            downloaded += len(data)
            if progress_cb and total:
                progress_cb(downloaded / total)


def apply_update(zip_path: Path, bundle_dir: Path):
    """Extract zip_path and copy UPDATE_FILES into bundle_dir.

    Returns list of file names that were replaced.
    """
    replaced = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(tmp_path)

        # The zip contains a single top-level folder; find it.
        roots = [p for p in tmp_path.iterdir() if p.is_dir()]
        src_root = roots[0] if roots else tmp_path

        for name in UPDATE_FILES:
            src = src_root / name
            if not src.exists():
                continue
            dst = bundle_dir / name
            shutil.copy2(src, dst)
            replaced.append(name)
    return replaced


def bundle_dir():
    """Directory containing the running app files (bundle root or repo root)."""
    return Path(__file__).resolve().parent


def relaunch():
    """Start a fresh copy of the app and exit this process."""
    script = bundle_dir() / "program_window.py"
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    subprocess.Popen(
        [sys.executable, str(script)],
        cwd=str(bundle_dir()),
        **kwargs,
    )
    os._exit(0)
