#!/bin/sh
# Build the Windows exe (and installer) on Linux with wine, like the mk* projects do.
#   tools/build-win.sh             dist/VideoCleanup.exe
#   tools/build-win.sh installer   that, and dist/installer/VideoCleanup_setup.exe
#
# PyInstaller cannot cross-compile, so it runs inside wine with a Windows Python. The first run
# creates a private wine prefix (default ~/.local/share/video_cleanup-wine, about 500 MB; delete it
# to start over) and puts Windows Python and PyInstaller in it (downloaded from python.org and PyPI).
# Your normal ~/.wine is not touched, except that the installer step runs Inno Setup from it:
# Inno Setup 6 or 7 must be installed there (as for the other mk* projects), or set ISCC=/path/ISCC.exe
# and INNO_PREFIX=<its wine prefix>.
# Settings:  PYVER (default 3.11.9)   VC_WINEPREFIX   INNO_PREFIX (default ~/.wine)
set -e
cd "$(dirname "$0")/.."
PYVER=${PYVER:-3.11.9}
command -v wine >/dev/null || { echo "wine is not installed (apt install wine)" >&2; exit 1; }
export WINEPREFIX=${VC_WINEPREFIX:-$HOME/.local/share/video_cleanup-wine}
export WINEARCH=win64 WINEDEBUG=-all
PYDIR='C:\Python'
PYEXE="$WINEPREFIX/drive_c/Python/python.exe"

if [ ! -f "$PYEXE" ]; then
  echo "== first run: installing Windows Python $PYVER into $WINEPREFIX"
  CACHE=${XDG_CACHE_HOME:-$HOME/.cache}/video_cleanup
  INST="$CACHE/python-$PYVER-amd64.exe"
  mkdir -p "$CACHE"
  [ -f "$INST" ] || curl -fL --progress-bar -o "$INST.part" "https://www.python.org/ftp/python/$PYVER/python-$PYVER-amd64.exe" && mv -f "$INST.part" "$INST"
  wine "$INST" /quiet InstallAllUsers=0 "TargetDir=$PYDIR" Include_launcher=0 Include_test=0 \
       Include_doc=0 Include_pip=1 Shortcuts=0 PrependPath=0 > /dev/null 2>&1 || true
  [ -f "$PYEXE" ] || { echo "installing Python under wine failed" >&2; exit 1; }
fi

echo "== PyInstaller"
wine "$PYDIR\\python.exe" -m pip install --quiet --disable-pip-version-check --no-warn-script-location -r requirements.txt 2>&1 | grep -v "^$" || true

echo "== building dist/VideoCleanup.exe"
LOG=$(mktemp)
wine "$PYDIR\\python.exe" build.py > "$LOG" 2>&1 || { tail -15 "$LOG"; echo "build failed, full log: $LOG" >&2; exit 1; }
rm -f "$LOG"
[ -f dist/VideoCleanup.exe ] || { echo "dist/VideoCleanup.exe was not produced" >&2; exit 1; }
echo "dist/VideoCleanup.exe  ($(du -h dist/VideoCleanup.exe | cut -f1))"

if [ "$1" = installer ]; then
  INNO_PREFIX=${INNO_PREFIX:-$HOME/.wine}
  ISCC=${ISCC:-$(ls -d "$INNO_PREFIX"/drive_c/Program\ Files/Inno\ Setup*/ISCC.exe "$INNO_PREFIX"/drive_c/Program\ Files\ \(x86\)/Inno\ Setup*/ISCC.exe 2>/dev/null | tail -1)}
  [ -n "$ISCC" ] || { echo "Inno Setup not found under wine ($INNO_PREFIX); install it there or set ISCC and INNO_PREFIX" >&2; exit 1; }
  echo "== Inno Setup: $ISCC"
  VERSION=$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' video_cleanup.py | head -1)
  WINEPREFIX=$INNO_PREFIX wine "$ISCC" "/DMyAppVersion=$VERSION" video_cleanup.iss 2>&1 | tail -4
  [ -f dist/installer/VideoCleanup_setup.exe ] || { echo "the installer was not produced" >&2; exit 1; }
  echo "dist/installer/VideoCleanup_setup.exe  ($(du -h dist/installer/VideoCleanup_setup.exe | cut -f1))"
fi
