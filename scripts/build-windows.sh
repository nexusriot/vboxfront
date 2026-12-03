#!/usr/bin/env bash
# vboxfront — Windows build: standalone .exe and Inno Setup installer
#
# Runs on Windows under Git Bash / MSYS2 (what GitHub's windows runners use
# for `shell: bash`). PyInstaller does not cross-compile, so on any other OS
# this script stops with a message instead of building a Linux binary under
# a Windows name.
#
# Usage:
#   scripts/build-windows.sh            # dist/vboxfront.exe
#   scripts/build-windows.sh installer  # also dist/vboxfront-<version>-setup.exe
#
# Needs Python 3.10+ (`py` or `python` on PATH). The installer also needs
# Inno Setup 6: ISCC from $ISCC, PATH, or its default install folder.
# VirtualBox is not needed to build, only to run the app.

set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$PWD"
APP="vboxfront"
mode="${1:-exe}"

case "$mode" in
    exe|installer) ;;
    *) echo "usage: $0 [exe|installer]" >&2; exit 2 ;;
esac

is_windows() {
    [ "${OS:-}" = "Windows_NT" ] && return 0
    case "$(uname -s 2>/dev/null)" in
        MINGW*|MSYS*|CYGWIN*) return 0 ;;
    esac
    return 1
}

if ! is_windows; then
    echo "error: the Windows build must run on Windows (Git Bash or MSYS2)." >&2
    echo "PyInstaller does not cross-compile; on $(uname -s) use 'make' or 'make deb'." >&2
    echo "CI builds the Windows exe and installer in the build-desktop job." >&2
    exit 1
fi

# APP_VERSION is the single source of truth. VERSION (from make / git
# describe) may carry a -N-gHASH-dirty suffix: fine for display, but Windows
# file versions must be purely numeric, so the numeric one comes from source.
APPVER="$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' "$ROOT/vboxfront_app/version.py")"
VERSION="${VERSION:-$APPVER}"
NUMERIC="$(printf '%s' "$APPVER" | grep -oE '^[0-9]+(\.[0-9]+){0,3}')"
[ -n "$NUMERIC" ] || { echo "error: APP_VERSION '$APPVER' is not numeric" >&2; exit 1; }

VENV="${VENV:-$ROOT/.venv-windows}"
VPY="$VENV/Scripts/python.exe"
if [ ! -x "$VPY" ]; then
    if command -v py >/dev/null 2>&1; then BASE=(py -3); else BASE=(python); fi
    echo ">> creating venv in $VENV"
    "${BASE[@]}" -m venv "$VENV"
fi

"$VPY" -m pip install --quiet --upgrade pip
"$VPY" -m pip install --quiet -r "$ROOT/requirements.txt" pyinstaller pillow

echo ">> rendering the icon"
QT_QPA_PLATFORM=offscreen "$VPY" "$ROOT/scripts/render_icon.py" "$ROOT/build/icon.png" 512
# The installer's own icon; PyInstaller makes the exe's from the PNG itself.
# Paths go in as arguments so Git Bash converts them for Windows Python.
"$VPY" -c 'import sys; from PIL import Image; Image.open(sys.argv[1]).save(sys.argv[2], sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])' \
    "$ROOT/build/icon.png" "$ROOT/build/icon.ico"

echo ">> building $APP.exe (VERSION=$VERSION)"
rm -rf "$ROOT/build/pyi" "$ROOT/dist/$APP.exe"
"$VPY" -m PyInstaller --noconfirm --clean \
    --distpath "$ROOT/dist" --workpath "$ROOT/build/pyi" "$ROOT/$APP.spec"

EXE="$ROOT/dist/$APP.exe"
[ -f "$EXE" ] || { echo "error: expected $EXE not produced" >&2; exit 1; }
echo "Built: $EXE"

[ "$mode" = "installer" ] || exit 0

find_iscc() {
    if [ -n "${ISCC:-}" ]; then echo "$ISCC"; return; fi
    if command -v iscc >/dev/null 2>&1; then command -v iscc; return; fi
    if command -v ISCC.exe >/dev/null 2>&1; then command -v ISCC.exe; return; fi
    local candidate
    for candidate in "/c/Program Files (x86)/Inno Setup 6/ISCC.exe" \
                     "/c/Program Files/Inno Setup 6/ISCC.exe" \
                     "${LOCALAPPDATA:-}/Programs/Inno Setup 6/ISCC.exe"; do
        [ -f "$candidate" ] && { echo "$candidate"; return; }
    done
}

ISCC_BIN="$(find_iscc)"
if [ -z "$ISCC_BIN" ]; then
    echo "error: Inno Setup 6 (ISCC.exe) not found." >&2
    echo "Install it from https://jrsoftware.org/isdl.php or set ISCC=/path/to/ISCC.exe" >&2
    exit 1
fi

echo ">> building the installer with $ISCC_BIN"
# MSYS turns /DName=value into a path unless told not to.
MSYS2_ARG_CONV_EXCL='*' "$ISCC_BIN" \
    "/DAppVersion=$VERSION" "/DAppNumericVersion=$NUMERIC" \
    "/DSourceDir=$(cygpath -w "$ROOT" 2>/dev/null || echo "$ROOT")" \
    "$(cygpath -w "$ROOT/scripts/windows/$APP.iss" 2>/dev/null || echo "$ROOT/scripts/windows/$APP.iss")"

SETUP="$ROOT/dist/$APP-$NUMERIC-setup.exe"
[ -f "$SETUP" ] || { echo "error: expected $SETUP not produced" >&2; exit 1; }
echo "Built: $SETUP"
