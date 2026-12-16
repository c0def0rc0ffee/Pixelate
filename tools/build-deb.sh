#!/usr/bin/env bash
# <summary>
# Builds the Debian package from a Dist stage that build-zip.sh has already
# version stamped and checked:
#
#     bash tools/build-deb.sh <dist stage> <version> <output folder> <python>
#
# Writes pixelate_<version>_all.deb.
# </summary>
# <param name="1">The Dist stage: the pixelate package, VERSION and LICENSE.</param>
# <param name="2">The version, which must match the stage's VERSION.</param>
# <param name="3">The folder to write the package to.</param>
# <param name="4">A Python whose environment was made from requirements.txt. The panel
# libraries are copied from it.</param>
# <remarks>
# Qt, Pillow, bleak and cryptography come from the distribution. The two panel
# libraries and crccheck are not packaged there, so they travel inside, in a vendor
# folder of their own, unchanged. Each must be at the version requirements.txt pins
# and match the checksums pip recorded when it was installed, so a library edited by
# hand in the environment stops the build.
#
# idotmatrix is under the GNU GPL version 3. Pixelate's own code stays MIT, which
# allows being combined with it, but the package as a whole is passed on under the
# GPL's terms. The copyright file says so, and all of the source is in the package.
#
# The package has no maintainer scripts: nothing is started, no setting is touched,
# and removing it leaves the user's settings alone.
# </remarks>
set -euo pipefail

die() { echo "ERROR: $*" >&2; exit 1; }
[[ $# -eq 4 ]] || { echo "usage: $0 <dist stage> <version> <output folder> <python>" >&2; exit 2; }
stage="$(cd "$1" && pwd)"; version="$2"; out="$(cd "$3" && pwd)"; python="$4"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "not a version: $version"
[[ "$(tr -d '[:space:]' < "$stage/VERSION")" == "$version" ]] || die "the stage is not stamped $version"
command -v dpkg-deb >/dev/null || die "dpkg-deb not found: sudo apt install dpkg"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
tree="$work/pixelate"
lib="$tree/usr/lib/pixelate"
doc="$tree/usr/share/doc/pixelate"
mkdir -p "$lib/vendor" "$doc" "$tree/usr/bin" "$tree/usr/share/applications" "$tree/DEBIAN"

# The application, and the VERSION file it reads from beside its package.
rsync -a --exclude='__pycache__/' "$stage/pixelate" "$lib/"
install -m 644 "$stage/VERSION" "$lib/VERSION"

# The libraries the distribution does not have.
"$python" - "$stage/requirements.txt" "$lib/vendor" "$doc" <<'PY'
"""<summary>Copy the bundled libraries, checking each file against what pip recorded.</summary>"""
import base64
import hashlib
import pathlib
import re
import shutil
import sys
from importlib.metadata import distribution

pins = dict(re.findall(r"^([A-Za-z0-9_-]+)==(\S+)$", pathlib.Path(sys.argv[1]).read_text(), re.M))
vendor, doc = pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])
for name in ("idotmatrix", "pypixelcolor", "crccheck"):
    dist = distribution(name)
    # crccheck is only there because pypixelcolor needs it, so it has no pin of its own.
    if name != "crccheck" and dist.version != pins.get(name):
        sys.exit(f"ERROR: {name} is {dist.version}, requirements.txt pins {pins.get(name)}")
    copied = 0
    for f in dist.files or []:
        if ".." in f.parts or f.suffix == ".pyc":
            continue
        info = f.parts[0].endswith(".dist-info")
        licence = info and re.search(r"licen[cs]e|copying", f.name, re.I)
        if info and not licence and f.name != "METADATA":
            continue  # pip's own notes, which can name folders on the build machine
        data = pathlib.Path(dist.locate_file(f)).read_bytes()
        if f.suffix == ".so":
            sys.exit(f"ERROR: {f} is compiled; the package is marked for every processor")
        if f.hash is None or f.hash.mode != "sha256" or \
                base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode() != f.hash.value:
            sys.exit(f"ERROR: {f} differs from what pip installed")
        target = vendor / f
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if licence:
            shutil.copyfile(target, doc / f"LICENSE.{name}")
        copied += 1
    if not (doc / f"LICENSE.{name}").exists():
        sys.exit(f"ERROR: no licence found for {name}")
    print(f"Bundled {name} {dist.version} ({copied} files)")
PY

# Icons, menu entry and launcher.
for png in "$stage"/pixelate/assets/pixelate-*.png; do
    size="$(basename "$png" .png)"; size="${size#pixelate-}"
    install -D -m 644 "$png" "$tree/usr/share/icons/hicolor/${size}x${size}/apps/pixelate.png"
done
install -D -m 644 "$stage/pixelate/assets/pixelate.svg" "$tree/usr/share/icons/hicolor/scalable/apps/pixelate.svg"
cat > "$tree/usr/share/applications/pixelate.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Version=1.5
Name=Pixelate
GenericName=LED Pixel Panel Controller
Comment=Draw pixel art and animations and send them to a 32x32 Bluetooth LED panel
Exec=pixelate
Icon=pixelate
Terminal=false
Categories=Graphics;Qt;
Keywords=LED;pixel;panel;Bluetooth;iDotMatrix;iPixel;
StartupNotify=true
StartupWMClass=pixelate
DESKTOP
cat > "$tree/usr/bin/pixelate" <<'SH'
#!/bin/sh
# <summary>Starts the packaged Pixelate with the libraries that came with it.</summary>
# <remarks>-I keeps Python from loading modules from the current folder, the user's own
# packages or anything named in the environment, which could otherwise stand in for the ones
# this was built with. The folders are added here rather than through PYTHONPATH, which -I
# ignores and which the browser opened for the release notes would inherit.</remarks>
exec /usr/bin/python3 -I -c '
import sys
sys.argv[0] = "pixelate"
sys.path[:0] = ["/usr/lib/pixelate", "/usr/lib/pixelate/vendor"]
from pixelate.gui import main
main()' "$@"
SH

{
    cat <<'TXT'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: Pixelate
Source: https://github.com/c0def0rc0ffee/Pixelate
Comment: Pixelate's own code is under the MIT licence. This package also holds
 idotmatrix, which is under the GNU GPL version 3, so the package as a whole
 is distributed under the terms of the GNU GPL version 3. Everything in it is
 Python source, in /usr/lib/pixelate.

Files: *
Copyright: 2026 c0def0rc0ffee
License: Expat

Files: usr/lib/pixelate/vendor/idotmatrix/*
Copyright: the idotmatrix authors
License: GPL-3
 The full text is in /usr/share/common-licenses/GPL-3 and in LICENSE.idotmatrix
 beside this file.

Files: usr/lib/pixelate/vendor/pypixelcolor/*
Copyright: the pypixelcolor authors
License: Expat
Comment: The licence is in LICENSE.pypixelcolor beside this file. The Unifont
 font it carries has its own, in
 /usr/lib/pixelate/vendor/pypixelcolor/fonts/UNIFONT_LICENSE.txt.

Files: usr/lib/pixelate/vendor/crccheck/*
Copyright: the crccheck authors
License: Expat
Comment: The licence is in LICENSE.crccheck beside this file.

License: Expat
TXT
    sed -e 's/^$/./' -e 's/^/ /' "$stage/LICENSE"
} > "$doc/copyright"

find "$tree" -type d -exec chmod 755 {} +
find "$tree" -type f -exec chmod 644 {} +
chmod 755 "$tree/usr/bin/pixelate"
cat > "$tree/DEBIAN/control" <<CTL
Package: pixelate
Version: $version
Architecture: all
Maintainer: c0def0rc0ffee <c0def0rc0ffee@users.noreply.github.com>
Installed-Size: $(du -sk --apparent-size "$tree/usr" | cut -f1)
Section: graphics
Priority: optional
Homepage: https://github.com/c0def0rc0ffee/Pixelate
Depends: python3 (>= 3.12), python3-pyside6.qtcore, python3-pyside6.qtgui, python3-pyside6.qtwidgets, python3-pyside6.qtnetwork, python3-pil, python3-bleak, python3-cryptography, fonts-dejavu-core, bluez
Recommends: pkexec, qt6-wayland
Description: desktop controller for 32x32 Bluetooth LED pixel panels
 Draw pixel art and animations, play built-in presets, send scrolling text
 and show a clock on an iDotMatrix or iPixel Color panel, over Bluetooth.
 A built-in simulator shows everything without a panel.
CTL
chmod 644 "$tree/DEBIAN/control"
( cd "$tree" && find usr -type f -print0 | LC_ALL=C sort -z | xargs -0 md5sum > DEBIAN/md5sums )
chmod 644 "$tree/DEBIAN/md5sums"
command -v desktop-file-validate >/dev/null && desktop-file-validate "$tree/usr/share/applications/pixelate.desktop"
dpkg-deb --root-owner-group --build "$tree" "$out/pixelate_${version}_all.deb" >/dev/null
