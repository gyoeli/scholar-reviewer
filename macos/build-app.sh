#!/usr/bin/env bash
# Build and install /Applications/Scholar Reviewer.app (native macOS WKWebView wrapper).
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_PATH="/Applications/Scholar Reviewer.app"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# 1. Generate a clean 1024x1024 macOS app icon PNG via CoreGraphics (Swift) and convert to .icns
cat > "$TMP_DIR/make_icon.swift" <<'EOF'
import Cocoa
let size: CGFloat = 1024
let img = NSImage(size: NSSize(width: size, height: size))
img.lockFocus()
let ctx = NSGraphicsContext.current!.cgContext
let rect = CGRect(x: 64, y: 64, width: 896, height: 896)
let bgPath = CGPath(roundedRect: rect, cornerWidth: 200, cornerHeight: 200, transform: nil)
ctx.addPath(bgPath)
ctx.clip()
let colors = [NSColor(red: 0.08, green: 0.11, blue: 0.18, alpha: 1).cgColor,
              NSColor(red: 0.15, green: 0.20, blue: 0.30, alpha: 1).cgColor] as CFArray
let grad = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: colors, locations: [0, 1])!
ctx.drawLinearGradient(grad, start: CGPoint(x: 0, y: 1024), end: CGPoint(x: 1024, y: 0), options: [])
// Accent circle
ctx.setFillColor(NSColor(red: 0.73, green: 0.11, blue: 0.11, alpha: 1).cgColor)
ctx.fillEllipse(in: CGRect(x: 212, y: 212, width: 600, height: 600))
// Bold crisp "SR" monogram
let para = NSMutableParagraphStyle(); para.alignment = .center
let attrs: [NSAttributedString.Key: Any] = [
    .font: NSFont.systemFont(ofSize: 330, weight: .heavy),
    .foregroundColor: NSColor.white,
    .paragraphStyle: para
]
NSString(string: "SR").draw(in: CGRect(x: 0, y: 295, width: 1024, height: 420), withAttributes: attrs)
img.unlockFocus()
let tiff = img.tiffRepresentation!
let rep = NSBitmapImageRep(data: tiff)!
let png = rep.representation(using: .png, properties: [:])!
try! png.write(to: URL(fileURLWithPath: CommandLine.arguments[1]))
EOF

swift "$TMP_DIR/make_icon.swift" "$TMP_DIR/icon.png"
ICONSET="$TMP_DIR/AppIcon.iconset"
mkdir -p "$ICONSET"
for s in 16 32 64 128 256 512; do
  sips -z "$s" "$s" "$TMP_DIR/icon.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  s2=$((s * 2))
  sips -z "$s2" "$s2" "$TMP_DIR/icon.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$TMP_DIR/AppIcon.icns"

# 2. Assemble .app bundle
rm -rf "$APP_PATH"
mkdir -p "$APP_PATH/Contents/MacOS" "$APP_PATH/Contents/Resources"
cp "$TMP_DIR/AppIcon.icns" "$APP_PATH/Contents/Resources/AppIcon.icns"

cat > "$APP_PATH/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>Scholar Reviewer</string>
  <key>CFBundleDisplayName</key>
  <string>Scholar Reviewer</string>
  <key>CFBundleIdentifier</key>
  <string>com.scholar-reviewer.app</string>
  <key>CFBundleVersion</key>
  <string>1.0</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>CFBundleExecutable</key>
  <string>ScholarReviewer</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
</dict>
</plist>
EOF

# 3. Compile Swift WKWebView app
swiftc -O -framework Cocoa -framework WebKit "$SCRIPT_DIR/App.swift" -o "$APP_PATH/Contents/MacOS/ScholarReviewer"

# 4. Register with LaunchServices so Spotlight finds it immediately
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP_PATH" >/dev/null 2>&1 || true
echo "OK: Built and installed $APP_PATH"
