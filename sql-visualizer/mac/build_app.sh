#!/usr/bin/env bash
# Builds "Row by Row.app" into sql-visualizer/dist/.
#  - On a Mac with Xcode command line tools (swiftc): a native WKWebView app, ad-hoc signed.
#  - Anywhere else (or with --launcher): a launcher app that opens the same offline page
#    in a Chrome/Edge/Brave app window, falling back to Safari.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
NAME="Row by Row"
OUT="$HERE/dist/$NAME.app"
MODE="native"
if [[ "${1:-}" == "--launcher" ]] || ! command -v swiftc >/dev/null 2>&1 || [[ "$(uname)" != "Darwin" ]]; then MODE="launcher"; fi

rm -rf "$OUT"
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources/web"
cp "$HERE/index.html" "$HERE/sql-asm.js" "$HERE/sql-js-LICENSE" "$OUT/Contents/Resources/web/"

cat > "$OUT/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>$NAME</string>
  <key>CFBundleDisplayName</key><string>$NAME</string>
  <key>CFBundleIdentifier</key><string>local.rowbyrow.app</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>RowByRow</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSPrincipalClass</key><string>NSApplication</string>
</dict></plist>
PLIST

if [[ "$MODE" == "native" ]]; then
  swiftc -O "$HERE/mac/main.swift" -o "$OUT/Contents/MacOS/RowByRow" -framework Cocoa -framework WebKit
  codesign --force --deep -s - "$OUT" >/dev/null 2>&1 || true
else
  cat > "$OUT/Contents/MacOS/RowByRow" <<'SH'
#!/bin/bash
WEB="$(cd "$(dirname "$0")/../Resources/web" && pwd)"
URL="file://$WEB/index.html"
PROFILE="$HOME/Library/Application Support/RowByRow"
for b in "Google Chrome" "Microsoft Edge" "Brave Browser" "Chromium"; do
  BIN="/Applications/$b.app/Contents/MacOS/$b"
  if [ -x "$BIN" ]; then exec "$BIN" --app="$URL" --user-data-dir="$PROFILE" --window-size=1400,900 --no-first-run --no-default-browser-check; fi
done
exec open -a Safari "$URL"
SH
  chmod +x "$OUT/Contents/MacOS/RowByRow"
fi
echo "Built ($MODE): $OUT"
