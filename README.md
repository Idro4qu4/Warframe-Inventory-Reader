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
- Optional but recommended: NVIDIA GPU + CUDA-capable PyTorch (big OCR speedup)

## Installation

1. Install the **CUDA build of PyTorch** first (skipping this gives you the
   slow CPU-only build):

   ```
   pip install torch torchvision --index-url https://download.pytorch.org/whl/cu132
   ```

   (Use `cu126`/`cu128` instead if `cu132` wheels aren't available for your
   setup. No NVIDIA GPU? Skip this step — CPU mode works, just slower.)

2. Install the remaining dependencies:

   ```
   pip install -r requirements.txt
   ```

3. Run the app:

   ```
   python program_window.py
   ```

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
- **Scan Region** — click **Calibrate**, then drag a rectangle over the
  inventory grid on screen (Esc or right-click cancels). The region is saved
  to `settings.json`. **Reset** restores the built-in default.

### Adding items manually

Type an item name in the Items tab and press Enter/Add — the app fuzzy-matches
it against the tradeable items list, fetches the live price, and saves it to
`raw_inventory.json`.

## Files

| File | Purpose |
|---|---|
| `program_window.py` | tkinter GUI (Scanner / Items / Settings tabs) |
| `scan_inventory.py` | OCR capture, item matching, Warframe.market API |
| `raw_inventory.json` | persisted item list with prices and icon paths |
| `settings.json` | theme + calibrated scan region |

## Notes

- Warframe.market rate limits (~3 requests/sec) are respected automatically;
  large inventories take a bit to price.
- The F8 hotkey is global — it toggles scanning even when the app isn't
  focused.
- Calibration covers the primary monitor only.
