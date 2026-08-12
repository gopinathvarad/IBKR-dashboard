#!/bin/zsh
set -euo pipefail

PROJECT_DIR="${0:A:h}"
APP_PATH="$PROJECT_DIR/dist/Atlas Portfolio.app"
RELEASE_DIR="$PROJECT_DIR/dist/release"
ARCHIVE_PATH="$RELEASE_DIR/Atlas-Portfolio-macOS.zip"

: "${APPLE_SIGNING_IDENTITY:?Set APPLE_SIGNING_IDENTITY to your Developer ID Application certificate name.}"
: "${NOTARY_PROFILE:?Set NOTARY_PROFILE to an xcrun notarytool keychain profile name.}"

[[ -d "$APP_PATH" ]] || { print -u2 "Build the app first with ./build_macos_app.sh"; exit 1; }
mkdir -p "$RELEASE_DIR"

# Sign nested executable code before the containing app. Credentials remain in
# Apple's keychain/notarytool profile and are never written into this project.
while IFS= read -r binary; do
  codesign --force --options runtime --timestamp --sign "$APPLE_SIGNING_IDENTITY" "$binary"
done < <(find "$APP_PATH/Contents/Resources/python" "$APP_PATH/Contents/Resources/vendor" \
  -type f \( -name '*.so' -o -name '*.dylib' \))
codesign --force --options runtime --timestamp --sign "$APPLE_SIGNING_IDENTITY" \
  "$APP_PATH/Contents/Resources/python/bin/python3.11"

codesign --force --deep --options runtime --timestamp --sign "$APPLE_SIGNING_IDENTITY" \
  "$APP_PATH/Contents/Resources/python"

codesign --force --options runtime --timestamp --sign "$APPLE_SIGNING_IDENTITY" \
  "$APP_PATH/Contents/MacOS/AtlasPortfolio"
codesign --force --options runtime --timestamp --sign "$APPLE_SIGNING_IDENTITY" "$APP_PATH"
codesign --verify --deep --strict --verbose=2 "$APP_PATH"

ditto -c -k --keepParent "$APP_PATH" "$ARCHIVE_PATH"
xcrun notarytool submit "$ARCHIVE_PATH" --keychain-profile "$NOTARY_PROFILE" --wait
xcrun stapler staple "$APP_PATH"
xcrun stapler validate "$APP_PATH"
spctl --assess --type execute --verbose=2 "$APP_PATH"
print "$ARCHIVE_PATH"
