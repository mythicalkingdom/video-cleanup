"""Build the Windows (or any-platform) GUI executable with PyInstaller.

    python build.py          # clean + build  ->  dist/VideoCleanup[.exe]
    python build.py clean    # just remove build artifacts

For the Windows installer, run Inno Setup afterwards:  iscc video_cleanup.iss
"""
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

APP_NAME = "VideoCleanup"
ENTRY_POINT = "video_cleanup_gui.py"      # imports video_cleanup.py, which PyInstaller follows
ICON_FILE = "video_cleanup.ico"
DATA_FILES = [("video_cleanup.png", ".")]


def run_command(cmd):
    print(f"Executing: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"Error executing command:\n{result.stderr}")
        sys.exit(result.returncode)
    return result.stdout


def clean():
    print("Cleaning build artifacts...")
    for d in ("build", "dist"):
        if os.path.exists(d):
            shutil.rmtree(d)
    spec_file = f"{APP_NAME}.spec"
    if os.path.exists(spec_file):
        os.remove(spec_file)
    for p in Path(".").rglob("__pycache__"):
        shutil.rmtree(p, ignore_errors=True)


def build():
    print(f"Building {APP_NAME} for {platform.system()}...")
    # "python -m PyInstaller" rather than the pyinstaller command: works without Scripts on PATH
    cmd = [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "--onefile", "--windowed",
           "--name", APP_NAME, ENTRY_POINT]
    if os.path.exists(ICON_FILE):
        cmd.extend(["--icon", ICON_FILE])
    for src, dest in DATA_FILES:
        if os.path.exists(src):
            sep = ";" if platform.system() == "Windows" else ":"   # PyInstaller's separator
            cmd.extend(["--add-data", f"{src}{sep}{dest}"])
        else:
            print(f"Warning: Data file {src} not found, skipping.")
    if platform.system() == "Windows":
        cmd.append("--noupx")        # UPX-packed exes trigger more antivirus false positives
    run_command(cmd)
    print("\nBuild complete! Executable is in the 'dist/' directory.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "clean":
        clean()
    else:
        clean()
        build()
