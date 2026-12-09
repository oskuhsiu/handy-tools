#!/usr/bin/env bash
set -euo pipefail

if [[ $# -gt 1 || ( $# -eq 1 && "$1" != "--open" ) ]]; then
    printf 'Usage: %s [--open]\n' "$0" >&2
    exit 2
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
swift build -c release
binary_directory="$(swift build -c release --show-bin-path)"

dist_directory="$PWD/dist"
bundle="$dist_directory/MessApp.app"
mkdir -p -- "$dist_directory"
staging_directory="$(mktemp -d "$dist_directory/.MessApp.XXXXXXXX")"
staged_bundle="$staging_directory/MessApp.app"
previous_bundle="$staging_directory/Previous.app"
trap '
    if [[ -e "$previous_bundle" && ! -e "$bundle" ]]; then
        mv -- "$previous_bundle" "$bundle"
    fi
    rm -rf -- "$staging_directory"
' EXIT

mkdir -p -- "$staged_bundle/Contents/MacOS"
install -m 755 "$binary_directory/MessApp" "$staged_bundle/Contents/MacOS/MessApp"
cat > "$staged_bundle/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>en</string>
    <key>CFBundleExecutable</key>
    <string>MessApp</string>
    <key>CFBundleIdentifier</key>
    <string>local.messapp.MessApp</string>
    <key>CFBundleName</key>
    <string>MessApp</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>1.0</string>
    <key>CFBundleVersion</key>
    <string>1</string>
    <key>LSMinimumSystemVersion</key>
    <string>14.0</string>
    <key>LSUIElement</key>
    <true/>
</dict>
</plist>
PLIST

/usr/bin/plutil -lint "$staged_bundle/Contents/Info.plist"
/usr/bin/codesign --force --sign - "$staged_bundle"
/usr/bin/codesign --verify "$staged_bundle"

if [[ -e "$bundle" ]]; then
    mv -- "$bundle" "$previous_bundle"
fi
mv -- "$staged_bundle" "$bundle"
printf 'Built %s\n' "$bundle"

if [[ $# -eq 1 ]]; then
    /usr/bin/open "$bundle"
fi
