#!/usr/bin/env bash
# Build "OpenChronicle Menu.app", the menu bar icon that shows whether the
# daemon is capturing and whether its models answer, with Start, Stop and
# Restart, then install and open it.
#
#   bash resources/build-menu-app.sh [destination folder]
#
# The destination defaults to $OPENCHRONICLE_ROOT or ~/.openchronicle. The app
# finds the CLI at venv/bin/openchronicle beside itself, or in ~/.openchronicle
# when it is installed elsewhere. Start uses the LaunchAgent
# io.openchronicle.daemon (see docs/troubleshooting.md, "Running at login").
#
# The app holds no macOS permission, so it can be rebuilt freely; it is a
# separate bundle from OpenChronicle.app, whose Accessibility grant a rebuild
# would void. Set CODESIGN_IDENTITY to sign with a certificate from
# `security find-identity -v -p codesigning`; the default "-" signs ad hoc.
# Safe to run on non-macOS: exits silently.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="${SCRIPT_DIR}/menu-app"
ICON_SVG="${SCRIPT_DIR}/alerts-app/AppIcon.svg"
DEST_DIR="${1:-${OPENCHRONICLE_ROOT:-${HOME}/.openchronicle}}"
APP="${DEST_DIR}/OpenChronicle Menu.app"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

ARCH=$(uname -m)
if [[ "${ARCH}" == "arm64" ]]; then
  TARGET="arm64-apple-macos13.0"
else
  TARGET="x86_64-apple-macos13.0"
fi

echo "[menu-app] Compiling ${SRC_DIR}/OpenChronicleMenu.swift"
mkdir -p /tmp/clang-module-cache
if ! CLANG_MODULE_CACHE_PATH=/tmp/clang-module-cache swiftc \
     "${SRC_DIR}/OpenChronicleMenu.swift" -o "${WORK}/openchronicle-menu" \
     -O -target "${TARGET}" -swift-version 5; then
  echo "[menu-app] swiftc failed. Install Xcode Command Line Tools: xcode-select --install" >&2
  exit 1
fi

echo "[menu-app] Rendering the icon"
qlmanage -t -s 1024 -o "${WORK}" "${ICON_SVG}" >/dev/null 2>&1
ICONSET="${WORK}/AppIcon.iconset"
mkdir -p "${ICONSET}"
for size in 16 32 128 256 512; do
  sips -z "${size}" "${size}" "${WORK}/AppIcon.svg.png" --out "${ICONSET}/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2))
  sips -z "${double}" "${double}" "${WORK}/AppIcon.svg.png" --out "${ICONSET}/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "${ICONSET}" -o "${WORK}/AppIcon.icns"

# Quit the running copy so the new build replaces it.
pkill -x openchronicle-menu 2>/dev/null || true

echo "[menu-app] Installing ${APP}"
rm -rf "${APP}"
mkdir -p "${APP}/Contents/MacOS" "${APP}/Contents/Resources"
cp "${SRC_DIR}/Info.plist" "${APP}/Contents/Info.plist"
cp "${WORK}/openchronicle-menu" "${APP}/Contents/MacOS/openchronicle-menu"
cp "${WORK}/AppIcon.icns" "${APP}/Contents/Resources/AppIcon.icns"
codesign --force --sign "${CODESIGN_IDENTITY:--}" "${APP}"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "${APP}"

open "${APP}"
echo "[menu-app] Done. Turn on \"Open Menu at Login\" in its menu to keep it after a restart."
