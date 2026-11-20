#!/usr/bin/env bash
# Build "OpenChronicle Alerts.app", which posts OpenChronicle's failure and
# recovery notifications under OpenChronicle's own name and icon, and install
# it where the alerts module looks for it.
#
#   bash resources/build-alerts-app.sh [destination folder]
#
# The destination defaults to $OPENCHRONICLE_ROOT or ~/.openchronicle. The
# script compiles the Swift source, renders the icon from AppIcon.svg, signs
# the bundle, and opens the app once so macOS asks whether OpenChronicle may
# send notifications. Until the app is installed and allowed, alerts are
# sent with osascript and appear under Script Editor.
#
# macOS can refuse notification permission to an app signed ad hoc, without
# asking. Set CODESIGN_IDENTITY to a signing identity from
# `security find-identity -v -p codesigning`, such as an Apple Development
# certificate, to sign with it instead; the default "-" signs ad hoc.
# Safe to run on non-macOS: exits silently.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="${SCRIPT_DIR}/alerts-app"
DEST_DIR="${1:-${OPENCHRONICLE_ROOT:-${HOME}/.openchronicle}}"
APP="${DEST_DIR}/OpenChronicle Alerts.app"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

ARCH=$(uname -m)
if [[ "${ARCH}" == "arm64" ]]; then
  TARGET="arm64-apple-macos12.0"
else
  TARGET="x86_64-apple-macos12.0"
fi

echo "[alerts-app] Compiling ${SRC_DIR}/OpenChronicleAlerts.swift"
mkdir -p /tmp/clang-module-cache
if ! CLANG_MODULE_CACHE_PATH=/tmp/clang-module-cache swiftc \
     "${SRC_DIR}/OpenChronicleAlerts.swift" -o "${WORK}/openchronicle-alerts" \
     -O -target "${TARGET}" -swift-version 5; then
  echo "[alerts-app] swiftc failed. Install Xcode Command Line Tools: xcode-select --install" >&2
  exit 1
fi

echo "[alerts-app] Rendering the icon"
qlmanage -t -s 1024 -o "${WORK}" "${SRC_DIR}/AppIcon.svg" >/dev/null 2>&1
ICONSET="${WORK}/AppIcon.iconset"
mkdir -p "${ICONSET}"
for size in 16 32 128 256 512; do
  sips -z "${size}" "${size}" "${WORK}/AppIcon.svg.png" --out "${ICONSET}/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2))
  sips -z "${double}" "${double}" "${WORK}/AppIcon.svg.png" --out "${ICONSET}/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "${ICONSET}" -o "${WORK}/AppIcon.icns"

echo "[alerts-app] Installing ${APP}"
rm -rf "${APP}"
mkdir -p "${APP}/Contents/MacOS" "${APP}/Contents/Resources"
cp "${SRC_DIR}/Info.plist" "${APP}/Contents/Info.plist"
cp "${WORK}/openchronicle-alerts" "${APP}/Contents/MacOS/openchronicle-alerts"
cp "${WORK}/AppIcon.icns" "${APP}/Contents/Resources/AppIcon.icns"
codesign --force --sign "${CODESIGN_IDENTITY:--}" "${APP}"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "${APP}"

echo "[alerts-app] Asking for notification permission"
open -n -a "${APP}"
echo "[alerts-app] Done. Allow notifications for OpenChronicle if macOS asks."
