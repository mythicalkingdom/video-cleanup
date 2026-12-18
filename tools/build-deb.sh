#!/usr/bin/env bash
# Build a Debian/Ubuntu package: dist/video-cleanup_<version>_all.deb
#
#   tools/build-deb.sh            # version taken from __version__ in video_cleanup.py
#   tools/build-deb.sh 1.5.0      # or give it
#
# Needs dpkg-deb (and fakeroot, if you are not root). Installs the two scripts under
# /usr/lib/video-cleanup, the commands `video-cleanup` (GUI) and `video-cleanup-cli`,
# man pages, a menu entry and the icon. Depends on python3, python3-tk and ffmpeg; recommends tkdnd (drag and drop).
set -euo pipefail
cd "$(dirname "$0")/.."

VERSION="${1:-$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' video_cleanup.py | head -1)}"
[[ "$VERSION" =~ ^[0-9][0-9A-Za-z.+~-]*$ ]] || { echo "bad version: '$VERSION'" >&2; exit 1; }
PKG=video-cleanup
ROOT="$(mktemp -d)"; trap 'rm -rf "$ROOT"' EXIT
STAGE="$ROOT/$PKG"
LIB="$STAGE/usr/lib/$PKG"
DOC="$STAGE/usr/share/doc/$PKG"

install -d "$LIB" "$STAGE/usr/bin" "$STAGE/DEBIAN" "$DOC" \
    "$STAGE/usr/share/applications" "$STAGE/usr/share/icons/hicolor/256x256/apps"
install -m 644 video_cleanup.py video_cleanup_gui.py video_cleanup.png "$LIB/"
install -m 644 video_cleanup.png "$STAGE/usr/share/icons/hicolor/256x256/apps/$PKG.png"

printf '#!/bin/sh\nexec python3 /usr/lib/%s/video_cleanup_gui.py "$@"\n' "$PKG" > "$STAGE/usr/bin/$PKG"
printf '#!/bin/sh\nexec python3 /usr/lib/%s/video_cleanup.py "$@"\n' "$PKG" > "$STAGE/usr/bin/$PKG-cli"
chmod 755 "$STAGE/usr/bin/$PKG" "$STAGE/usr/bin/$PKG-cli"

cat > "$STAGE/usr/share/applications/$PKG.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Video Cleanup
Comment=Remove advertisement chapters from MP4 files without re-encoding
Exec=$PKG
Icon=$PKG
Terminal=false
Categories=AudioVideo;Video;
Keywords=video;ads;advertisement;cut;crop;ffmpeg;
DESKTOP

install -d "$STAGE/usr/share/man/man1"
for page in man/*.1; do
    gzip -9n -c "$page" > "$STAGE/usr/share/man/man1/$(basename "$page").gz"
    chmod 644 "$STAGE/usr/share/man/man1/$(basename "$page").gz"
done

install -m 644 README.md "$DOC/README.md"
cat > "$DOC/copyright" <<'COPYRIGHT'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: Video Cleanup
Source: https://github.com/mythicalkingdom/video-cleanup

Files: *
Copyright: 2026 Video Cleanup authors
License: GPL-3+

License: GPL-3+
 This program is free software: you can redistribute it and/or modify it under
 the terms of the GNU General Public License as published by the Free Software
 Foundation, either version 3 of the License, or (at your option) any later
 version.
 .
 On Debian systems, the complete text of the GNU General Public License
 version 3 can be found in /usr/share/common-licenses/GPL-3.
COPYRIGHT
printf '%s (%s) stable; urgency=low\n\n  * Release %s.\n\n -- Video Cleanup <noreply@users.noreply.github.com>  %s\n' \
    "$PKG" "$VERSION" "$VERSION" "$(date -R)" | gzip -9n > "$DOC/changelog.gz"
chmod 644 "$DOC"/* "$STAGE/usr/share/applications/$PKG.desktop"

SIZE=$(du -sk --exclude=DEBIAN "$STAGE" | cut -f1)
cat > "$STAGE/DEBIAN/control" <<CONTROL
Package: $PKG
Version: $VERSION
Section: video
Priority: optional
Architecture: all
Depends: python3 (>= 3.10), python3-tk, ffmpeg
Recommends: tkdnd
Installed-Size: $SIZE
Maintainer: Video Cleanup <noreply@users.noreply.github.com>
Homepage: https://github.com/mythicalkingdom/video-cleanup
Description: remove advertisement chapters from MP4 files without re-encoding
 Cuts the advertisement chapters out of downloaded MP4 files. Only the short
 stretch next to each cut is re-encoded, so cuts are exact and the rest of the
 video is copied untouched. Can also skip the start/end, crop, re-encode the
 whole video at a chosen quality, and carry subtitles over.
 .
 Includes a Tk window (video-cleanup) and a command-line tool
 (video-cleanup-cli).
CONTROL

mkdir -p dist
OUT="dist/${PKG}_${VERSION}_all.deb"
if [ "$(id -u)" = 0 ]; then
    dpkg-deb --root-owner-group -Zxz --build "$STAGE" "$OUT" >/dev/null
else
    fakeroot dpkg-deb --root-owner-group -Zxz --build "$STAGE" "$OUT" >/dev/null
fi
echo "built $OUT"
