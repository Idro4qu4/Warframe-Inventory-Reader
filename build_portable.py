"""Build self-contained portable bundles (CPU + GPU) of the inventory reader.

Each bundle contains the Python embeddable distro with all dependencies
installed into its site-packages, the application source, and a run.bat
launcher - no Python install required on the target machine.

Usage:
    python build_portable.py --variant cpu
    python build_portable.py --variant gpu
    python build_portable.py --variant all
"""

import argparse
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / ".build_cache"
BUILD_DIR = ROOT / "build"
DIST_DIR = ROOT / "dist"

PYTHON_VERSION = "3.13.17"
EMBED_URL = (
    f"https://www.python.org/ftp/python/{PYTHON_VERSION}/"
    f"python-{PYTHON_VERSION}-embed-amd64.zip"
)
GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"

VARIANTS = {
    "cpu": {
        "torch_index": "https://download.pytorch.org/whl/cpu",
        "req_files": ["requirements.txt", "requirements-cpu.txt"],
    },
    "gpu": {
        "torch_index": "https://download.pytorch.org/whl/cu132",
        "req_files": ["requirements.txt", "requirements-gpu.txt"],
    },
}

# Files copied from the repo into each bundle root
APP_FILES = ["program_window.py", "scan_inventory.py", "updater.py", "icon.png"]

RUN_BAT = """@echo off
cd /d "%~dp0"
start "" "%~dp0python\\pythonw.exe" "%~dp0program_window.py"
"""

# GPU launcher: installs CUDA torch into the bundle on first run (~3 GB
# one-time download), then starts the GUI. CPU torch stays untouched if the
# user later runs run.bat.
RUN_GPU_BAT = """@echo off
cd /d "%~dp0"

"%~dp0python\\python.exe" -c "import torch, sys; sys.exit(0 if torch.cuda.is_available() else 1)"
if errorlevel 1 (
    echo CUDA torch not found - downloading GPU build (~3 GB, one-time)...
    "%~dp0python\\python.exe" -m pip install --no-cache-dir --upgrade torch torchvision --index-url https://download.pytorch.org/whl/cu132
    if errorlevel 1 (
        echo GPU install failed - launch CPU mode instead?
        pause
        start "" "%~dp0python\\pythonw.exe" "%~dp0program_window.py"
        exit /b
    )
)

start "" "%~dp0python\\pythonw.exe" "%~dp0program_window.py"
"""

BUNDLE_README = """Warframe Inventory Reader

- run.bat      - CPU mode (works immediately, slower OCR)
- run_gpu.bat  - NVIDIA GPU mode; downloads CUDA torch (~3 GB) on first run,
                 then starts the app. One-time download per bundle.

Double-click either to start. settings.json / raw_inventory.json are created
next to the .bat files on first use.

- The first scan downloads ~100 MB of OCR models to %%USERPROFILE%%\\.EasyOCR
- If Windows SmartScreen warns, click "More info" -> "Run anyway"
"""


def log(msg):
    print(f"[build] {msg}", flush=True)


def download(url, dest: Path):
    if dest.exists():
        log(f"cached: {dest.name}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    log(f"downloading {url}")
    urllib.request.urlretrieve(url, dest)


def run(cmd, cwd=None):
    log("+ " + " ".join(str(c) for c in cmd))
    subprocess.run([str(c) for c in cmd], cwd=cwd, check=True)


def setup_python(bundle: Path):
    """Extract the embeddable Python distro into bundle/python and fix paths."""
    py_dir = bundle / "python"
    embed_zip = CACHE_DIR / f"python-{PYTHON_VERSION}-embed-amd64.zip"
    download(EMBED_URL, embed_zip)

    log("extracting embeddable python")
    with zipfile.ZipFile(embed_zip) as z:
        z.extractall(py_dir)

    # ._pth controls sys.path for embeddable Python. Add site-packages and
    # enable `site` so pip-installed packages (and .pth files) work.
    pth = py_dir / "python313._pth"
    pth.write_text(
        "python313.zip\n.\nLib\\site-packages\nimport site\n",
        encoding="utf-8",
    )

    graft_tkinter(py_dir)

    exe = py_dir / "python.exe"
    get_pip = CACHE_DIR / "get-pip.py"
    download(GET_PIP_URL, get_pip)

    log("installing pip")
    run([exe, get_pip])
    return exe


def graft_tkinter(py_dir: Path):
    """Copy tkinter from the running Python install into the embeddable distro.

    The embeddable package ships without tkinter. We reuse the interpreter's
    own Lib/tkinter package, _tkinter.pyd, tcl/tk runtime DLLs, and tcl data -
    same minor version (3.13) so the ABI matches.
    """
    host = Path(sys.base_prefix)  # e.g. .../Python313
    site_packages = py_dir / "Lib" / "site-packages"

    shutil.copytree(host / "Lib" / "tkinter", site_packages / "tkinter")
    shutil.copy2(host / "DLLs" / "_tkinter.pyd", site_packages / "_tkinter.pyd")
    for dll in ("tcl86t.dll", "tk86t.dll", "zlib1.dll"):
        shutil.copy2(host / "DLLs" / dll, py_dir / dll)
    shutil.copytree(host / "tcl", py_dir / "tcl")
    log("grafted tkinter from host Python")


def install_deps(exe: Path, variant: str):
    cfg = VARIANTS[variant]
    log(f"installing torch/torchvision from {cfg['torch_index']}")
    run([
        exe, "-m", "pip", "install", "--no-cache-dir",
        "torch", "torchvision",
        "--index-url", cfg["torch_index"],
    ])
    log("installing requirements")
    req_args = []
    for name in cfg["req_files"]:
        req_args += ["-r", str(ROOT / name)]
    run([exe, "-m", "pip", "install", "--no-cache-dir"] + req_args)


def assemble_bundle(variant: str):
    name = f"WarframeInventoryReader-{variant}"
    bundle = BUILD_DIR / name
    if bundle.exists():
        log(f"removing stale bundle {name}")
        shutil.rmtree(bundle)
    bundle.mkdir(parents=True)

    exe = setup_python(bundle)
    install_deps(exe, variant)

    for fname in APP_FILES:
        shutil.copy2(ROOT / fname, bundle / fname)

    (bundle / "run.bat").write_text(RUN_BAT, encoding="utf-8")
    (bundle / "run_gpu.bat").write_text(RUN_GPU_BAT, encoding="utf-8")
    (bundle / "README.txt").write_text(BUNDLE_README, encoding="utf-8")
    return bundle


def zip_bundle(bundle: Path):
    DIST_DIR.mkdir(exist_ok=True)
    out = DIST_DIR / f"{bundle.name}.zip"
    if out.exists():
        out.unlink()
    log(f"zipping -> {out}")
    shutil.make_archive(str(out.with_suffix("")), "zip", root_dir=bundle.parent,
                        base_dir=bundle.name)
    size_gb = out.stat().st_size / 1024**3
    log(f"done: {out} ({size_gb:.2f} GB)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--variant", choices=["cpu", "gpu", "all"], default="all")
    args = parser.parse_args()

    variants = ["cpu", "gpu"] if args.variant == "all" else [args.variant]
    for variant in variants:
        log(f"=== building {variant} variant ===")
        bundle = assemble_bundle(variant)
        zip_bundle(bundle)

    log("all done")


if __name__ == "__main__":
    main()
