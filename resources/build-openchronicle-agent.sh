#!/usr/bin/env bash
# Build OpenChronicle.app, the launcher that holds the daemon's TCC grant.
# Safe to run on non-macOS — exits silently.
#
# The bundle is ad-hoc signed, so its Accessibility grant is pinned to the
# agent binary's cdhash. Rebuilding mints a new cdhash and silently revokes
# the grant, which is why this script is a no-op when the binary is already
# up to date. After a genuine rebuild, re-add the app under
# System Settings → Privacy & Security → Accessibility.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${SCRIPT_DIR}/openchronicle-agent.c"

INSTALL_HOME="${1:-${OPENCHRONICLE_INSTALL_HOME:-$HOME/.openchronicle}}"
APP="${INSTALL_HOME}/OpenChronicle.app"
OUT="${APP}/Contents/MacOS/openchronicle-agent"

if [[ ! -f "${SRC}" ]]; then
  echo "[openchronicle-agent] Source not found: ${SRC}" >&2
  exit 1
fi

if [[ -f "${OUT}" && "${OUT}" -nt "${SRC}" ]]; then
  echo "[openchronicle-agent] Binary is up to date, skipping compile."
  exit 0
fi

ARCH=$(uname -m)
if [[ "${ARCH}" == "arm64" ]]; then
  TARGET="arm64-apple-macos13.0"
else
  TARGET="x86_64-apple-macos13.0"
fi

mkdir -p "${APP}/Contents/MacOS"

cat > "${APP}/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleIdentifier</key>
    <string>io.openchronicle.agent</string>
    <key>CFBundleName</key>
    <string>OpenChronicle</string>
    <key>CFBundleDisplayName</key>
    <string>OpenChronicle</string>
    <key>CFBundleExecutable</key>
    <string>openchronicle-agent</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>1.0</string>
    <key>CFBundleVersion</key>
    <string>1</string>
    <key>LSUIElement</key>
    <true/>
</dict>
</plist>
PLIST

echo "[openchronicle-agent] Compiling ${SRC} → ${OUT}"
if ! clang "${SRC}" -o "${OUT}" -O2 -Wall -Wextra -target "${TARGET}"; then
  echo "[openchronicle-agent] clang failed." >&2
  echo "[openchronicle-agent] Install Xcode Command Line Tools: xcode-select --install" >&2
  exit 1
fi

codesign --force --sign - --identifier io.openchronicle.agent "${APP}"
codesign --verify --strict "${APP}"

echo "[openchronicle-agent] Built ${APP}"
echo "[openchronicle-agent] Grant it Accessibility: System Settings → Privacy & Security → Accessibility"
