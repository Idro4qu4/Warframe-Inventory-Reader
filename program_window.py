"""Warframe Inventory Reader - tkinter GUI.

Three tabs:
  - Scanner: start/stop/pause the OCR scan, watch live log output
  - Items:   card list with icons, prices, search, add-by-name, remove
  - Settings: theme selection and scan-region calibration

All scanner/network work runs in daemon threads; UI updates are marshalled
to the main thread via root.after(). Item cards are persistent per-slug
widgets so refreshes only create/update what changed.
"""

import json
import os
import sys
import tempfile
import threading
from pathlib import Path

# Ensure the app directory is importable when running from the portable
# bundle (embeddable Python does not put the script dir on sys.path)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkinter as tk
from tkinter import ttk, messagebox

try:
    import ctypes
    # Physical pixels so calibrated region coordinates match what mss captures
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

import scan_inventory
import updater

SETTINGS_PATH = "settings.json"

WINDOW_SIZES = [
    "800x600", "1024x768", "1280x720", "1280x800", "1366x768",
    "1600x900", "1920x1080", "2560x1440",
]
DEFAULT_WINDOW_SIZE = "1280x800"

THEMES = {
    "Light": {
        "bg": "#f0f0f0",
        "panel": "#ffffff",
        "fg": "#1a1a1a",
        "text_bg": "#ffffff",
        "text_fg": "#1a1a1a",
        "entry_bg": "#ffffff",
        "entry_fg": "#1a1a1a",
        "border": "#cccccc",
    },
    "Dark": {
        "bg": "#1e1e1e",
        "panel": "#2d2d2d",
        "fg": "#e0e0e0",
        "text_bg": "#1e1e1e",
        "text_fg": "#e0e0e0",
        "entry_bg": "#3c3c3c",
        "entry_fg": "#e0e0e0",
        "border": "#555555",
    },
    "Warframe": {
        "bg": "#141a24",
        "panel": "#1f2a3a",
        "fg": "#e8eef7",
        "text_bg": "#10151d",
        "text_fg": "#e8eef7",
        "entry_bg": "#2a3850",
        "entry_fg": "#e8eef7",
        "border": "#4a6fa5",
    },
}


class ProgramWindow:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title(f"Warframe Inventory Reader v{updater.APP_VERSION}")
        self.root.geometry(self._load_window_size())
        self.root.resizable(False, False)  # fixed size; presets in Settings
        self.root.iconphoto(False, tk.PhotoImage(file="icon.png"))
        self._update_checking = False
        self._pending_update = None               # release info awaiting download

        # ---- State ----
        self._region = self._load_region()          # custom OCR crop box or None
        self.pause_event = None                     # set = OCR capture paused
        self.current_theme = self._load_theme()
        self.ocr_device = self._load_ocr_device()   # 'auto' | 'gpu' | 'cpu'

        self.scan_results = []                      # latest priced results
        self._items_results = []                    # results backing the Items tab
        self._item_icons = {}                       # slug -> PNG bytes (None = failed)
        self._item_images = {}                      # slug -> PhotoImage (keeps refs alive)
        self._item_labels = {}                      # slug -> stat label widgets
        self._item_cards = {}                       # slug -> card Frame widget
        self._visible_entries = []                  # filtered entries backing the grid
        self._msg_label = None                      # empty-state label in Items tab

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        self._build_scanner_tab(self.notebook)
        self._build_items_tab(self.notebook)
        self._build_settings_tab(self.notebook)

        # Bind events
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)
        self.root.bind("<ButtonRelease-1>", self._on_button_release)

        self.apply_theme(self.current_theme)
        self._load_initial_items()
        self.check_updates(manual=False)  # silent background check

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_scanner_tab(self, notebook):
        """Scanner tab: status, control buttons, progress, log output."""
        scan_tab = tk.Frame(notebook)
        notebook.add(scan_tab, text="Scanner")

        main_frame = tk.Frame(scan_tab)
        main_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        tk.Label(main_frame, text="Warframe Inventory Reader",
                 font=("Arial", 16, "bold")).pack(pady=(0, 20))

        self.status_label = tk.Label(main_frame, text="Ready to start", font=("Arial", 10))
        self.status_label.pack(pady=10)

        self.start_button = tk.Button(
            main_frame, text="Start Reading", command=self.start_reading,
            bg="#4CAF50", fg="white", font=("Arial", 12, "bold")
        )
        self.start_button.pack(pady=20)

        self.stop_button = tk.Button(
            main_frame, text="Stop Reading", command=self.stop_reading,
            bg="#f44336", fg="white", font=("Arial", 12, "bold")
        )
        self.stop_button.pack(pady=20)
        self.stop_button.config(state=tk.DISABLED)

        self.pause_button = tk.Button(
            main_frame, text="Pause Scan", command=self.toggle_pause,
            bg="#FF9800", fg="white", font=("Arial", 12, "bold")
        )
        self.pause_button.pack(pady=20)
        self.pause_button.config(state=tk.DISABLED)

        self.fetch_button = tk.Button(
            main_frame, text="Fetch Saved Items", command=self.fetch_saved_items,
            bg="#2196F3", fg="white", font=("Arial", 12, "bold")
        )
        self.fetch_button.pack(pady=20)

        self.progress = ttk.Progressbar(main_frame, mode="indeterminate")
        self.progress.pack(fill=tk.X, pady=10)

        results_frame = tk.LabelFrame(main_frame, text="Results", font=("Arial", 12, "bold"))
        results_frame.pack(fill=tk.BOTH, expand=True, pady=10)

        # Scrolling text widget that receives scanner log output
        self.results_text = tk.Text(results_frame, wrap=tk.WORD, font=("Consolas", 10))
        scrollbar = tk.Scrollbar(results_frame, orient=tk.VERTICAL, command=self.results_text.yview)
        self.results_text.configure(yscrollcommand=scrollbar.set)
        self.results_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

    def _build_items_tab(self, notebook):
        """Items tab: add/search controls above a scrollable card list."""
        items_tab = tk.Frame(notebook)
        notebook.add(items_tab, text="Items")

        # Header row: manual add + status + search filter
        items_header = tk.Frame(items_tab)
        items_header.pack(fill=tk.X, padx=10, pady=(10, 0))

        tk.Label(items_header, text="Add item:", font=("Arial", 10)).pack(side=tk.LEFT)
        self.add_entry = tk.Entry(items_header, width=30, font=("Arial", 10))
        self.add_entry.pack(side=tk.LEFT, padx=6)
        self.add_entry.bind("<Return>", lambda e: self.add_item())
        self.add_button = tk.Button(
            items_header, text="Add", command=self.add_item,
            bg="#FF9800", fg="white", font=("Arial", 10, "bold")
        )
        self.add_button.pack(side=tk.LEFT)
        self.items_status = tk.Label(items_header, text="", font=("Arial", 9))
        self.items_status.pack(side=tk.LEFT, padx=10)

        tk.Label(items_header, text="Search:", font=("Arial", 10)).pack(side=tk.LEFT, padx=(16, 0))
        self.search_entry = tk.Entry(items_header, width=20, font=("Arial", 10))
        self.search_entry.pack(side=tk.LEFT, padx=6)
        self.search_entry.bind("<KeyRelease>", self._on_search)
        self._search_after = None  # pending debounced re-sync

        # Scrollable canvas holding the item cards
        self.items_canvas = tk.Canvas(items_tab, highlightthickness=0)
        items_scroll = ttk.Scrollbar(items_tab, orient="vertical", command=self.items_canvas.yview)
        self.items_canvas.configure(yscrollcommand=items_scroll.set)
        self.items_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, pady=(6, 0))
        items_scroll.pack(side=tk.RIGHT, fill=tk.Y, pady=(6, 0))

        self.items_frame = tk.Frame(self.items_canvas)
        # Fixed geometry: width tracks the canvas, height set by _layout_cards.
        # Without this the grid's propagated width feeds back and grows forever.
        self.items_frame.grid_propagate(False)
        self._grid_cols = 1
        self._grid_cols_configured = 0
        self._layout_after = None  # pending debounced card reflow
        self._resize_pending = False  # set while the window is being resized
        self.items_canvas.create_window((0, 0), window=self.items_frame, anchor="nw")
        # Stretch the inner frame to canvas width so the card grid can wrap
        self.items_canvas.bind("<Configure>", self._on_items_canvas_resize)
        self.items_frame.bind("<Configure>", self._on_items_frame_configure)
        self.items_canvas.bind_all(
            "<MouseWheel>",
            lambda e: self.items_canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        )

        self.items_placeholder = tk.Label(
            self.items_frame,
            text="No items yet - run a scan, fetch saved items, or add one above.",
            font=("Arial", 12)
        )
        self.items_placeholder.grid(row=0, column=0, pady=40)

    def _build_settings_tab(self, notebook):
        """Settings tab: theme picker and scan-region calibration."""
        settings_tab = tk.Frame(notebook)
        notebook.add(settings_tab, text="Settings")

        settings_frame = tk.Frame(settings_tab)
        settings_frame.pack(fill=tk.X, padx=20, pady=20)

        tk.Label(settings_frame, text="Theme:", font=("Arial", 12, "bold")).grid(
            row=0, column=0, sticky="w", pady=8
        )
        self.theme_var = tk.StringVar(value=self.current_theme)
        theme_box = ttk.Combobox(
            settings_frame,
            textvariable=self.theme_var,
            values=list(THEMES.keys()),
            state="readonly",
            width=20
        )
        theme_box.grid(row=0, column=1, sticky="w", padx=10, pady=8)
        theme_box.bind("<<ComboboxSelected>>", self.on_theme_change)

        tk.Label(settings_frame, text="Window Size:", font=("Arial", 12, "bold")).grid(
            row=1, column=0, sticky="w", pady=8
        )
        self.size_var = tk.StringVar(value=self._load_window_size())
        size_box = ttk.Combobox(
            settings_frame,
            textvariable=self.size_var,
            values=WINDOW_SIZES,
            state="readonly",
            width=20
        )
        size_box.grid(row=1, column=1, sticky="w", padx=10, pady=8)
        size_box.bind("<<ComboboxSelected>>", self.on_size_change)

        tk.Label(settings_frame, text="Scan Region:", font=("Arial", 12, "bold")).grid(
            row=2, column=0, sticky="w", pady=8
        )
        self.region_label = tk.Label(settings_frame, text="", font=("Arial", 10))
        self.region_label.grid(row=2, column=1, sticky="w", padx=10, pady=8)

        region_btn_frame = tk.Frame(settings_frame)
        region_btn_frame.grid(row=2, column=2, sticky="w", padx=10, pady=8)
        tk.Button(
            region_btn_frame, text="Calibrate", command=self.calibrate_region,
            bg="#4CAF50", fg="white", font=("Arial", 10, "bold")
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            region_btn_frame, text="Reset", command=self.reset_region,
            bg="#757575", fg="white", font=("Arial", 10, "bold")
        ).pack(side=tk.LEFT)
        self._update_region_label()

        tk.Label(settings_frame, text="OCR Device:", font=("Arial", 12, "bold")).grid(
            row=3, column=0, sticky="w", pady=8
        )
        self.device_var = tk.StringVar(value=self.ocr_device)
        device_box = ttk.Combobox(
            settings_frame,
            textvariable=self.device_var,
            values=["auto", "gpu", "cpu"],
            state="readonly",
            width=20
        )
        device_box.grid(row=3, column=1, sticky="w", padx=10, pady=8)
        device_box.bind("<<ComboboxSelected>>", self.on_device_change)

        tk.Label(
            settings_frame,
            text="auto uses GPU if CUDA torch is installed; takes effect on the next scan.",
            font=("Arial", 9), fg="#888888"
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(0, 8))

        tk.Label(settings_frame, text="Updates:", font=("Arial", 12, "bold")).grid(
            row=5, column=0, sticky="w", pady=8
        )
        tk.Label(
            settings_frame, text=f"v{updater.APP_VERSION}", font=("Arial", 10)
        ).grid(row=5, column=1, sticky="w", padx=10, pady=8)
        tk.Button(
            settings_frame, text="Check for Updates",
            command=lambda: self.check_updates(manual=True),
            bg="#4CAF50", fg="white", font=("Arial", 10, "bold")
        ).grid(row=5, column=2, sticky="w", padx=10, pady=8)

        self.update_status_label = tk.Label(
            settings_frame, text="", font=("Arial", 9), fg="#888888"
        )
        self.update_status_label.grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(0, 8)
        )

    # ------------------------------------------------------------------
    # Settings persistence (settings.json)
    # ------------------------------------------------------------------

    def _load_settings(self):
        """Read settings.json; returns {} if missing or invalid."""
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_setting(self, key, value):
        """Merge one key into settings.json without clobbering the rest."""
        settings = self._load_settings()
        settings[key] = value
        try:
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2)
        except Exception:
            pass

    def _load_theme(self):
        theme = self._load_settings().get("theme")
        return theme if theme in THEMES else "Dark"

    def _save_theme(self, theme):
        self._save_setting("theme", theme)

    def _load_ocr_device(self):
        device = self._load_settings().get("ocr_device")
        return device if device in ("auto", "gpu", "cpu") else "auto"

    def on_device_change(self, event=None):
        self.ocr_device = self.device_var.get()
        self._save_setting("ocr_device", self.ocr_device)

    def _load_window_size(self):
        size = self._load_settings().get("window_size")
        return size if size in WINDOW_SIZES else DEFAULT_WINDOW_SIZE

    def on_size_change(self, event=None):
        size = self.size_var.get()
        self.root.geometry(size)
        self._save_setting("window_size", size)

    def _load_region(self):
        """Return the calibrated scan region dict, or None for the default."""
        region = self._load_settings().get("region")
        if isinstance(region, dict) and all(
            k in region for k in ("top", "left", "width", "height")
        ):
            return region
        return None

    def _save_region(self, region):
        self._save_setting("region", region)

    def reset_region(self):
        """Remove the custom scan region and fall back to the default box"""
        settings = self._load_settings()
        settings.pop("region", None)
        try:
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2)
        except Exception:
            pass
        self._region = None
        self._update_region_label()

    def on_theme_change(self, event=None):
        theme = self.theme_var.get()
        if theme in THEMES:
            self.current_theme = theme
            self._save_theme(theme)
            self.apply_theme(theme)

    # ------------------------------------------------------------------
    # Scan region calibration
    # ------------------------------------------------------------------

    def _update_region_label(self):
        if self._region:
            r = self._region
            self.region_label.config(
                text=f"custom ({r['left']}, {r['top']}, {r['width']}x{r['height']})"
            )
        else:
            self.region_label.config(text="default")

    def calibrate_region(self):
        """Fullscreen overlay: drag a rectangle to set the OCR scan region."""
        overlay = tk.Toplevel(self.root)
        overlay.attributes("-fullscreen", True, "-topmost", True, "-alpha", 0.35)
        overlay.configure(bg="#000000", cursor="crosshair")
        overlay.overrideredirect(True)

        canvas = tk.Canvas(overlay, bg="#000000", highlightthickness=0, cursor="crosshair")
        canvas.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            overlay,
            text="Drag a rectangle over the inventory grid   •   Esc / right-click to cancel",
            fg="white", bg="#000000", font=("Arial", 12, "bold")
        ).place(relx=0.5, rely=0.03, anchor="n")

        state = {"start": None, "rect": None}

        def on_press(event):
            state["start"] = (event.x, event.y)
            if state["rect"] is not None:
                canvas.delete(state["rect"])
            state["rect"] = canvas.create_rectangle(
                event.x, event.y, event.x, event.y,
                outline="#00ff88", width=3
            )

        def on_drag(event):
            if state["start"] is None or state["rect"] is None:
                return
            x0, y0 = state["start"]
            canvas.coords(state["rect"], x0, y0, event.x, event.y)

        def on_release(event):
            if state["start"] is None:
                return
            x0, y0 = state["start"]
            left, right = sorted((x0, event.x))
            top, bottom = sorted((y0, event.y))
            overlay.destroy()
            if right - left < 10 or bottom - top < 10:
                return
            region = {
                "top": top,
                "left": left,
                "width": right - left,
                "height": bottom - top
            }
            self._region = region
            self._save_region(region)
            self._update_region_label()

        def cancel(event=None):
            overlay.destroy()

        canvas.bind("<ButtonPress-1>", on_press)
        canvas.bind("<B1-Motion>", on_drag)
        canvas.bind("<ButtonRelease-1>", on_release)
        canvas.bind("<ButtonPress-3>", cancel)
        overlay.bind("<Escape>", cancel)
        canvas.focus_set()

    # ------------------------------------------------------------------
    # Theming
    # ------------------------------------------------------------------

    def apply_theme(self, theme_name):
        """Apply a named theme to ttk styles and all classic tk widgets."""
        theme = THEMES[theme_name]
        self.current_theme = theme_name
        self.root.configure(bg=theme["bg"])

        # ttk widgets via clam style
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=theme["panel"])
        style.configure("TLabel", background=theme["panel"], foreground=theme["fg"])
        style.configure("TButton", background=theme["panel"], foreground=theme["fg"])
        style.configure("TEntry", fieldbackground=theme["entry_bg"], foreground=theme["entry_fg"])
        style.configure("TCombobox", fieldbackground=theme["entry_bg"], foreground=theme["entry_fg"], background=theme["panel"],
                        bordercolor=theme["border"], lightcolor=theme["panel"], darkcolor=theme["panel"],
                        troughcolor=theme["bg"], arrowcolor=theme["fg"],
                        selectbackground=theme["border"], selectforeground=theme["entry_fg"])
        # readonly comboboxes fall back to the light fill without this map
        style.map(
            "TCombobox",
            fieldbackground=[
                ("readonly", theme["entry_bg"]),
                ("disabled", theme["panel"]),
            ],
            background=[
                ("readonly", theme["panel"]),
                ("active", theme["border"]),
            ],
            foreground=[
                ("readonly", theme["entry_fg"]),
                ("disabled", "#888888"),
            ],
        )
        style.configure("TNotebook", background=theme["bg"], borderwidth=0)
        style.configure("TNotebook.Tab", background=theme["panel"], foreground=theme["fg"], padding=[12, 6])
        style.map("TNotebook.Tab", background=[("selected", theme["border"])], foreground=[("selected", theme["fg"])])
        style.configure("Vertical.TScrollbar", background=theme["panel"], troughcolor=theme["bg"], borderwidth=0, arrowcolor=theme["fg"])
        style.configure("TScrollbar", background=theme["panel"], troughcolor=theme["bg"], borderwidth=0, arrowcolor=theme["fg"])
        self.root.option_add("*ComboboxPopdown*Background", theme["panel"])
        style.configure("Horizontal.TProgressbar", background="#4CAF50", troughcolor=theme["panel"], borderwidth=0)
        style.configure("TLabelframe", background=theme["panel"], foreground=theme["fg"], bordercolor=theme["border"])
        style.configure("TLabelframe.Label", background=theme["panel"], foreground=theme["fg"])

        # ttk.Combobox drop-down lists are plain tk Listboxes - theme them too
        self.root.option_add("*Listbox*Background", theme["entry_bg"])
        self.root.option_add("*Listbox*Foreground", theme["entry_fg"])
        self.root.option_add("*TCombobox*Listbox*Background", theme["entry_bg"])
        self.root.option_add("*TCombobox*Listbox*Foreground", theme["entry_fg"])
        self.root.option_add("*Listbox*selectBackground", theme["border"])
        self.root.option_add("*Listbox*selectForeground", theme["entry_fg"])

        # classic tk widgets via recursive walk
        self._theme_widgets(self.root, theme)

        # item card borders
        for card in self._item_cards.values():
            try:
                card.configure(highlightbackground=theme["border"])
            except tk.TclError:
                pass

    def _theme_widgets(self, widget, theme):
        """Recursively apply theme colors to classic tk widgets."""
        cls = widget.winfo_class()
        try:
            if cls in ("Frame", "TFrame", "Canvas", "LabelFrame"):
                widget.configure(bg=theme["panel"])
            elif cls in ("Label", "TLabel"):
                if getattr(widget, "_price_tag", False):
                    # keep the custom price color, but track theme background
                    widget.configure(bg=theme["panel"])
                else:
                    widget.configure(bg=theme["panel"], fg=theme["fg"])
            elif cls == "Text":
                widget.configure(bg=theme["text_bg"], fg=theme["text_fg"], insertbackground=theme["text_fg"])
            elif cls == "Entry":
                widget.configure(bg=theme["entry_bg"], fg=theme["entry_fg"], insertbackground=theme["entry_fg"])
            elif cls == "Listbox":
                widget.configure(
                    bg=theme["entry_bg"], fg=theme["entry_fg"],
                    selectbackground=theme["border"], selectforeground=theme["entry_fg"]
                )
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            self._theme_widgets(child, theme)

    # ------------------------------------------------------------------
    # Scanner tab actions
    # ------------------------------------------------------------------

    def start_reading(self):
        """Start the inventory reading process"""
        self.status_label.config(text="Starting inventory reading...")
        self.start_button.config(state=tk.DISABLED)
        self.stop_button.config(state=tk.NORMAL)
        self.progress.start()
        self.results_text.delete(1.0, tk.END)
        self.scan_results = []
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.pause_button.config(state=tk.NORMAL, text="Pause Scan")

        # Run the inventory scanning in a separate thread to avoid blocking the UI
        self.scan_thread = threading.Thread(target=self.run_inventory_scan, daemon=True)
        self.scan_thread.start()

    def toggle_pause(self):
        """Pause or resume OCR capture without stopping the scan"""
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.pause_button.config(text="Pause Scan")
            self.status_label.config(text="Scanning...")
        else:
            self.pause_event.set()
            self.pause_button.config(text="Resume Scan")
            self.status_label.config(text="Paused")

    def run_inventory_scan(self):
        """Worker thread: run the scanner and marshal the result to the UI"""
        try:
            results = scan_inventory.run_scan(
                stop_event=self.stop_event,
                log_callback=lambda msg: self.root.after(0, self.append_log, msg),
                region=self._region,
                pause_event=self.pause_event,
                ocr_device=self.ocr_device,
            )
            self.scan_results = results or []
        except Exception as e:
            self.scan_results = []
            self.root.after(0, self.append_log, f"Error: {e}")

        self.root.after(0, self.complete_reading)

    def append_log(self, msg):
        """Append a log line to the results text box (main thread only)"""
        self.results_text.insert(tk.END, msg + "\n")
        self.results_text.see(tk.END)

    def complete_reading(self):
        """Re-enable controls and show results when a scan finishes"""
        self.progress.stop()
        stopped = self.stop_event.is_set()
        self.status_label.config(
            text="Reading stopped!" if stopped else "Reading complete!"
        )
        self.start_button.config(state=tk.NORMAL)
        self.stop_button.config(state=tk.DISABLED)
        self.pause_button.config(state=tk.DISABLED)
        self.display_items(self.scan_results)
        self.results_text.see(tk.END)

    def stop_reading(self):
        """Signal the scan thread to stop after its current step"""
        self.status_label.config(text="Stopping...")
        self.stop_event.set()

    def fetch_saved_items(self):
        """Fetch saved items from raw_inventory.json in a background thread"""
        self.status_label.config(text="Fetching saved items...")
        self.fetch_button.config(state=tk.DISABLED)
        self.results_text.delete(1.0, tk.END)

        def worker():
            try:
                results = scan_inventory.fetch_saved_items(
                    log_callback=lambda msg: self.root.after(0, self.append_log, msg)
                )
            except Exception as e:
                results = []
                self.root.after(0, self.append_log, f"Error: {e}")
            self.root.after(0, self.fetch_done, results)

        threading.Thread(target=worker, daemon=True).start()

    def fetch_done(self, results):
        """Re-enable UI after fetching saved items"""
        self.status_label.config(text="Fetch complete!")
        self.fetch_button.config(state=tk.NORMAL)
        self.scan_results = results or []
        self._refresh_results(self.scan_results)
        self.results_text.see(tk.END)

    # ------------------------------------------------------------------
    # Items tab actions
    # ------------------------------------------------------------------

    def _load_initial_items(self):
        """Load saved items from raw_inventory.json on startup (background thread)"""
        def worker():
            items = scan_inventory.load_saved_items()
            self.root.after(0, self._initial_items_loaded, items)

        threading.Thread(target=worker, daemon=True).start()

    def _initial_items_loaded(self, items):
        """Show saved items in the Items tab (main thread only)"""
        self.scan_results = items or []
        if items:
            self.items_status.config(text=f"Loaded {len(items)} saved items")
        self.display_items(self.scan_results)

    def add_item(self):
        """Add an item by name: fuzzy-match it, fetch its price, save it"""
        name = self.add_entry.get().strip()
        if not name:
            self.items_status.config(text="Enter an item name first.")
            return

        self.add_button.config(state=tk.DISABLED)
        self.items_status.config(text="Adding...")

        def worker():
            try:
                entry, error = scan_inventory.add_item_by_name(
                    name,
                    log_callback=lambda msg: self.root.after(0, self.append_log, msg),
                )
            except Exception as e:
                entry, error = None, str(e)
            self.root.after(0, self._add_item_done, entry, error)

        threading.Thread(target=worker, daemon=True).start()

    def _add_item_done(self, entry, error):
        self.add_button.config(state=tk.NORMAL)
        if error:
            self.items_status.config(text=error)
            messagebox.showerror("Add Item", error)
            return

        self.items_status.config(text=f"Added {entry['item']}")
        self.add_entry.delete(0, tk.END)

        # Merge into current results (replace same slug) and re-sort
        self.scan_results = [e for e in self.scan_results if e.get("slug") != entry["slug"]]
        self.scan_results.append(entry)
        self.scan_results.sort(key=lambda x: x.get("lowest_plat", 0), reverse=True)
        self._refresh_results(self.scan_results)

    def remove_item(self, entry):
        """Remove an item from raw_inventory.json and the Items tab"""
        slug = entry.get("slug")
        scan_inventory.remove_saved_item(slug)
        self._items_results = [e for e in self._items_results if e.get("slug") != slug]
        self.scan_results = [e for e in self.scan_results if e.get("slug") != slug]
        self._item_icons.pop(slug, None)
        self.items_status.config(text=f"Removed {entry.get('item', slug)}")
        self._sync_items()

    def refresh_item(self, entry):
        """Re-fetch live prices for a single item in a background thread"""
        slug = entry.get("slug")
        self.items_status.config(text=f"Refreshing {entry.get('item', slug)}...")

        def worker():
            try:
                updated = scan_inventory.refresh_item_price(slug)
            except Exception:
                updated = None
            self.root.after(0, self._on_item_refreshed, slug, updated)

        threading.Thread(target=worker, daemon=True).start()

    def _on_item_refreshed(self, slug, updated):
        """Merge the refreshed entry back into the list (main thread only)"""
        if updated is None:
            self.items_status.config(text="Refresh failed - item not found or fetch error.")
            return

        for i, e in enumerate(self._items_results):
            if e.get("slug") == slug:
                self._items_results[i] = updated
                break
        else:
            self._items_results.append(updated)
        self.scan_results = [
            updated if e.get("slug") == slug else e for e in self.scan_results
        ]
        self._items_results.sort(key=lambda x: x.get("lowest_plat", 0), reverse=True)
        self.items_status.config(text=f"Refreshed {updated['item']}")
        self._sync_items()

    # ------------------------------------------------------------------
    # Items tab rendering
    # ------------------------------------------------------------------

    def display_items(self, results):
        """Update the Items tab, downloading only missing icons in background"""
        self._items_results = results or []
        # Keep cached icons/images for slugs still present; only new ones download
        valid_slugs = {e.get("slug") for e in self._items_results}
        self._item_icons = {k: v for k, v in self._item_icons.items() if k in valid_slugs}
        self._item_images = {k: v for k, v in self._item_images.items() if k in valid_slugs}

        if not self._items_results:
            self._sync_items()
            return

        def worker():
            icons = scan_inventory.fetch_item_icons(self._items_results, self._item_icons)
            self.root.after(0, self._icons_loaded, icons)

        threading.Thread(target=worker, daemon=True).start()

    def _icons_loaded(self, icons):
        """Store downloaded icons and sync the item list (main thread only)"""
        self._item_icons = icons
        self._sync_items()

    def _on_search(self, event=None):
        """Re-sync the item list after typing pauses (debounced)"""
        if not self._items_results:
            return
        if self._search_after:
            self.root.after_cancel(self._search_after)
        self._search_after = self.root.after(200, self._sync_items)

    _PRICE_PINK = "#FF6EB4"   # lowest sell price
    _PRICE_GREEN = "#3DDC84"  # top buy price
    _CARD_MIN_W = 240         # min card width used for grid column math

    def _stat_cell(self, parent, name, color=None):
        """One stat cell: 'Name:' label + value label. Returns the value label."""
        cell = tk.Frame(parent, bg=parent.cget("bg"))
        tk.Label(
            cell, text=f"{name}:", font=("Arial", 9),
            bg=parent.cget("bg"), fg="#999999"
        ).pack(side=tk.LEFT)
        value = tk.Label(
            cell, text="-", font=("Arial", 10, "bold"),
            bg=parent.cget("bg"), fg=color or "#e0e0e0"
        )
        value.pack(side=tk.LEFT, padx=(3, 0))
        if color:
            value._price_tag = True  # keep color through theme changes
        return cell, value

    def _update_card_stats(self, stats, entry):
        """Refresh a card's stat labels from an entry dict"""
        stats["name"].config(text=entry["item"])
        stats["lowest"].config(text=f"{entry['lowest_plat']} P")
        stats["sellers"].config(text=str(entry["online_sellers"]))
        stats["buy"].config(text=f"{entry['highest_buy']} P")
        stats["supply"].config(text=str(entry["supply_and_demand_ratio"]))
        stats["updated"].config(
            text=f"updated {entry.get('last_updated') or 'unknown'}"
        )

    def _refresh_results(self, results):
        """Update the Items tab, preferring text-only updates over rebuilds.

        If the item set and ordering are unchanged (e.g. only prices moved),
        just update each card's stats. Otherwise do a full display_items().
        """
        results = results or []
        same_slugs = bool(results) and {e.get("slug") for e in results} == set(self._item_labels)
        same_order = [e.get("slug") for e in results] == [e.get("slug") for e in self._items_results]

        if same_slugs and same_order:
            for entry in results:
                stats = self._item_labels.get(entry.get("slug"))
                if stats is not None:
                    self._update_card_stats(stats, entry)
            self._items_results = results
            return

        self.display_items(results)

    def _sync_items(self):
        """Reconcile item cards with current results (main thread only).

        Cards are persistent per-slug widgets arranged in a wrapping grid:
        existing cards are reused, new items get one new card, removed items
        lose theirs, and _layout_cards() reflows on every sync/resize.
        """
        theme = THEMES[self.current_theme]
        query = self.search_entry.get().strip().lower()
        results = [
            e for e in self._items_results
            if not query or query in e.get("item", "").lower()
        ]
        self._visible_entries = results
        visible_slugs = {e.get("slug") for e in results}

        # Remove the initial placeholder / empty-state label if present
        if self.items_placeholder is not None:
            self.items_placeholder.destroy()
            self.items_placeholder = None
        if self._msg_label is not None:
            self._msg_label.destroy()
            self._msg_label = None

        # Destroy cards for items no longer visible (removed or filtered out)
        for slug in list(self._item_cards):
            if slug not in visible_slugs:
                self._item_cards.pop(slug).destroy()
                self._item_labels.pop(slug, None)
                self._item_images.pop(slug, None)

        if not results:
            msg = f"No items match '{query}'." if query else "No items found."
            self._msg_label = tk.Label(
                self.items_frame,
                text=msg,
                font=("Arial", 12)
            )
            self._msg_label.grid(row=0, column=0, pady=40)
            self._theme_widgets(self.items_frame, theme)
            return

        # Create missing cards and update stats
        for entry in results:
            slug = entry.get("slug")
            if slug not in self._item_cards:
                self._item_cards[slug] = self._make_card(entry, theme)
            else:
                self._update_card_stats(self._item_labels[slug], entry)

        self._layout_cards()

    def _layout_cards(self):
        """Grid visible cards into as many equal columns as fit the canvas"""
        cols = max(1, min(self._grid_cols, max(1, len(self._visible_entries))))
        # Reset weights on previously configured columns so shrinking the
        # window doesn't leave empty weighted columns consuming space
        for c in range(cols, self._grid_cols_configured):
            self.items_frame.grid_columnconfigure(c, weight=0, uniform="")
        for c in range(cols):
            self.items_frame.grid_columnconfigure(c, weight=1, uniform="cards")
        self._grid_cols_configured = max(cols, self._grid_cols_configured)
        for i, entry in enumerate(self._visible_entries):
            card = self._item_cards.get(entry.get("slug"))
            if card is None:
                continue
            if card.winfo_manager():
                card.grid_forget()
            card.grid(
                row=i // cols, column=i % cols,
                padx=8, pady=10, sticky="nsew"
            )
        # Frame height = sum of row heights so the canvas scrollregion works.
        # Let geometry settle first - reqheight is ~1 for not-yet-mapped cards.
        self.root.update_idletasks()
        row_heights = {}
        for i, entry in enumerate(self._visible_entries):
            card = self._item_cards.get(entry.get("slug"))
            if card is None:
                continue
            r = i // cols
            row_heights[r] = max(row_heights.get(r, 0), card.winfo_reqheight())
        height = sum(h + 20 for h in row_heights.values())  # +20 = pady*2
        self.items_frame.configure(height=max(height, 1))

    def _on_items_canvas_resize(self, event):
        """Track canvas width while resizing; reflow happens on mouse release"""
        self.items_frame.configure(width=event.width)
        self._grid_cols = max(1, event.width // (self._CARD_MIN_W + 32))
        self._note_resize()

    def _on_items_frame_configure(self, event):
        """Update scroll region; reflow happens on mouse release"""
        self.items_canvas.configure(scrollregion=self.items_canvas.bbox("all"))
        self._note_resize()

    def _note_resize(self):
        """Mark a resize in progress; layout on release (or after 500ms idle)"""
        self._resize_pending = True
        if self._layout_after is not None:
            self.root.after_cancel(self._layout_after)
        self._layout_after = self.root.after(500, self._finish_resize)

    def _on_button_release(self, event=None):
        """Reflow the card grid as soon as the mouse button is let go"""
        if not self._resize_pending:
            return
        if self._layout_after is not None:
            self.root.after_cancel(self._layout_after)
            self._layout_after = None
        self._finish_resize()

    def _finish_resize(self):
        self._layout_after = None
        self._resize_pending = False
        self._layout_cards()

    def _make_card(self, entry, theme):
        """Create an item card: name, icon, stat grid, updated line, buttons"""
        card = tk.Frame(
            self.items_frame,
            bg=theme["panel"],
            highlightbackground=theme["border"],
            highlightthickness=1,
            bd=0
        )
        inner = tk.Frame(card, bg=theme["panel"])
        inner.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        slug = entry.get("slug")
        stats = {}

        stats["name"] = tk.Label(
            inner, text=entry["item"], font=("Arial", 10, "bold"),
            bg=theme["panel"], fg=theme["fg"], wraplength=200,
            justify=tk.CENTER
        )
        stats["name"].grid(row=0, column=0, columnspan=2, pady=(0, 6))

        img = self._item_images.get(slug)
        if img is None:
            icon_bytes = self._item_icons.get(slug)
            if icon_bytes:
                try:
                    img = tk.PhotoImage(data=icon_bytes).subsample(2, 2)
                    self._item_images[slug] = img
                except tk.TclError:
                    img = None
        img_label = tk.Label(inner, bg=theme["panel"])
        if img is not None:
            img_label.config(image=img)
        else:
            img_label.config(text="?", font=("Arial", 16), fg=theme["fg"])
        img_label.grid(row=1, column=0, columnspan=2, pady=(0, 6))

        # Stat grid: two columns, two rows
        stats_grid = tk.Frame(inner, bg=theme["panel"])
        stats_grid.grid(row=2, column=0, columnspan=2, pady=(0, 4))
        stats_grid.grid_columnconfigure(0, weight=1)
        stats_grid.grid_columnconfigure(1, weight=1)

        cell, stats["lowest"] = self._stat_cell(
            stats_grid, "Lowest sell", self._PRICE_PINK
        )
        cell.grid(row=0, column=0, sticky="w", padx=4)
        cell, stats["sellers"] = self._stat_cell(stats_grid, "Sellers")
        cell.grid(row=0, column=1, sticky="w", padx=4)
        cell, stats["buy"] = self._stat_cell(
            stats_grid, "Top buy", self._PRICE_GREEN
        )
        cell.grid(row=1, column=0, sticky="w", padx=4)
        cell, stats["supply"] = self._stat_cell(stats_grid, "Supply")
        cell.grid(row=1, column=1, sticky="w", padx=4)

        stats["updated"] = tk.Label(
            inner, text="", font=("Arial", 8),
            bg=theme["panel"], fg="#888888"
        )
        stats["updated"].grid(row=3, column=0, columnspan=2, pady=(0, 4))

        # Buttons: Remove | Refresh, 5px apart
        btn_row = tk.Frame(inner, bg=theme["panel"])
        btn_row.grid(row=4, column=0, columnspan=2, pady=(4, 0))

        tk.Button(
            btn_row, text="Remove",
            command=lambda e=entry: self.remove_item(e),
            bg="#f44336", fg="white",
            font=("Arial", 9, "bold"), width=8, relief=tk.FLAT
        ).pack(side=tk.LEFT, padx=(0, 5), fill=tk.X, expand=True)

        tk.Button(
            btn_row, text="Refresh",
            command=lambda e=entry: self.refresh_item(e),
            bg="#2196F3", fg="white",
            font=("Arial", 9, "bold"), width=8, relief=tk.FLAT
        ).pack(side=tk.LEFT, padx=(5, 0), fill=tk.X, expand=True)

        self._item_labels[slug] = stats
        self._update_card_stats(stats, entry)
        return card

    # ------------------------------------------------------------------
    # Self-updates (GitHub releases)
    # ------------------------------------------------------------------

    def _set_update_status(self, text):
        self.update_status_label.config(text=text)

    def check_updates(self, manual=False):
        """Check GitHub for a newer release in a background thread."""
        if self._update_checking:
            return
        self._update_checking = True
        if manual:
            self._set_update_status("Checking for updates...")

        def work():
            info = updater.check_latest()
            self.root.after(
                0, lambda: self._on_update_check(info, manual)
            )

        threading.Thread(target=work, daemon=True).start()

    def _on_update_check(self, info, manual):
        self._update_checking = False
        if info is None:
            if manual:
                self._set_update_status("")
                messagebox.showerror(
                    "Update Check",
                    "Couldn't reach GitHub. Check your connection and try again."
                )
            return

        if not updater.is_newer(info["tag"]):
            if manual:
                self._set_update_status("")
                messagebox.showinfo(
                    "Up to Date",
                    f"You're running the latest version (v{updater.APP_VERSION})."
                )
            return

        self._pending_update = info
        self._set_update_status(f"Update available: {info['tag']}")
        notes = (info["body"] or "")[:500]
        if messagebox.askyesno(
            "Update Available",
            f"{info['name']} is available (you're on v{updater.APP_VERSION}).\n\n"
            f"{notes}\n\nDownload and install now?"
        ):
            self.download_update(info)

    def download_update(self, info):
        """Download the release zip, apply it, then offer a restart."""
        if not info.get("asset_url"):
            self._set_update_status("No download available for this release.")
            return
        self._set_update_status("Downloading update...")

        def work():
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    zip_path = Path(tmp) / "update.zip"
                    updater.download_asset(
                        info["asset_url"],
                        zip_path,
                        progress_cb=lambda f: self.root.after(
                            0,
                            lambda f=f: self._set_update_status(
                                f"Downloading update... {f:.0%}"
                            ),
                        ),
                    )
                    replaced = updater.apply_update(
                        zip_path, updater.bundle_dir()
                    )
                self.root.after(
                    0, lambda: self._on_update_done(info, len(replaced))
                )
            except Exception as e:
                self.root.after(
                    0,
                    lambda: (
                        self._set_update_status(""),
                        messagebox.showerror("Update Failed", str(e)),
                    ),
                )

        threading.Thread(target=work, daemon=True).start()

    def _on_update_done(self, info, file_count):
        self._pending_update = None
        self._set_update_status(f"Updated to {info['tag']} - restart to apply.")
        if messagebox.askyesno(
            "Update Installed",
            f"Updated {file_count} files to {info['tag']}.\n\nRestart now?"
        ):
            updater.relaunch()

    # ------------------------------------------------------------------
    # Window lifecycle
    # ------------------------------------------------------------------

    def on_closing(self):
        """Confirm before quitting"""
        if messagebox.askokcancel("Quit", "Do you want to quit?"):
            self.root.destroy()


if __name__ == "__main__":
    app = ProgramWindow()
    app.root.mainloop()
