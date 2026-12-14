#!/usr/bin/env bash
# Build OpenChronicle.app: the menu bar app that runs the daemon as its
# child, holds its Accessibility grant, and posts its alerts.
#
#   bash resources/build-openchronicle-agent.sh [install root]
#
# The install root defaults to $OPENCHRONICLE_INSTALL_HOME or ~/.openchronicle.
#
# macOS pins the Accessibility grant to the app's code signature. Set
# CODESIGN_IDENTITY to a certificate from
# `security find-identity -v -p codesigning`, such as an Apple Development
# certificate, and the grant follows the certificate, so later rebuilds keep
# it. The default "-" signs ad hoc, which pins the grant to this exact
# binary: every rebuild then silently revokes it. That is why this script
# skips the build when the app is newer than its sources; set FORCE=1 to
# rebuild anyway. After a build that changes the signature, re-add the app
# under System Settings > Privacy & Security > Accessibility.
#
# The script does not start or restart the app; the caller does.
# Safe to run on non-macOS: exits silently.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="${SCRIPT_DIR}/agent-app"
SOURCES=("${SRC_DIR}/OpenChronicle.swift" "${SRC_DIR}/Info.plist" "${SRC_DIR}/AppIcon.svg")

INSTALL_HOME="${1:-${OPENCHRONICLE_INSTALL_HOME:-$HOME/.openchronicle}}"
APP="${INSTALL_HOME}/OpenChronicle.app"
OUT="${APP}/Contents/MacOS/openchronicle-agent"

for src in "${SOURCES[@]}"; do
  [[ -f "${src}" ]] || { echo "[openchronicle-agent] Source not found: ${src}" >&2; exit 1; }
done

if [[ -z "${FORCE:-}" && -f "${OUT}" && -f "${APP}/Contents/Resources/AppIcon.icns" ]]; then
  stale=0
  for src in "${SOURCES[@]}"; do
    [[ "${src}" -nt "${OUT}" ]] && stale=1
  done
  if [[ "${stale}" == 0 ]]; then
    echo "[openchronicle-agent] App is up to date, skipping the build."
    exit 0
  fi
fi

ARCH=$(uname -m)
if [[ "${ARCH}" == "arm64" ]]; then
  TARGET="arm64-apple-macos13.0"
else
  TARGET="x86_64-apple-macos13.0"
fi

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

echo "[openchronicle-agent] Compiling ${SRC_DIR}/OpenChronicle.swift"
mkdir -p /tmp/clang-module-cache
if ! CLANG_MODULE_CACHE_PATH=/tmp/clang-module-cache swiftc \
     "${SRC_DIR}/OpenChronicle.swift" -o "${WORK}/openchronicle-agent" \
     -O -target "${TARGET}" -swift-version 5; then
  echo "[openchronicle-agent] swiftc failed. Install Xcode Command Line Tools: xcode-select --install" >&2
  exit 1
fi

echo "[openchronicle-agent] Rendering the icon"
qlmanage -t -s 1024 -o "${WORK}" "${SRC_DIR}/AppIcon.svg" >/dev/null 2>&1
ICONSET="${WORK}/AppIcon.iconset"
mkdir -p "${ICONSET}"
for size in 16 32 128 256 512; do
  sips -z "${size}" "${size}" "${WORK}/AppIcon.svg.png" --out "${ICONSET}/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2))
  sips -z "${double}" "${double}" "${WORK}/AppIcon.svg.png" --out "${ICONSET}/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "${ICONSET}" -o "${WORK}/AppIcon.icns"

echo "[openchronicle-agent] Installing ${APP}"
rm -rf "${APP}"
mkdir -p "${APP}/Contents/MacOS" "${APP}/Contents/Resources"
cp "${SRC_DIR}/Info.plist" "${APP}/Contents/Info.plist"
cp "${WORK}/openchronicle-agent" "${OUT}"
cp "${WORK}/AppIcon.icns" "${APP}/Contents/Resources/AppIcon.icns"
codesign --force --sign "${CODESIGN_IDENTITY:--}" --identifier io.openchronicle.agent "${APP}"
codesign --verify --strict "${APP}"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "${APP}"

echo "[openchronicle-agent] Built ${APP}"
echo "[openchronicle-agent] Grant it Accessibility: System Settings > Privacy & Security > Accessibility"
