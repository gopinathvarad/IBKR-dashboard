#!/bin/zsh
set -euo pipefail

PROJECT_DIR="${0:A:h}"
APP_DIR="$PROJECT_DIR/dist/Atlas Portfolio.app"
CONTENTS_DIR="$APP_DIR/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"
RESOURCES_DIR="$CONTENTS_DIR/Resources"
BACKEND_DIR="$RESOURCES_DIR/backend"
VENDOR_DIR="$RESOURCES_DIR/vendor"
PYTHON_DIR="$RESOURCES_DIR/python"
PYTHON_SOURCE="/opt/homebrew/opt/python@3.11/Frameworks/Python.framework/Versions/3.11"
BUILD_PYTHON="$PYTHON_SOURCE/bin/python3.11"

if [[ ! -x "$BUILD_PYTHON" ]]; then
  print -u2 "Python 3.11 build runtime was not found at $BUILD_PYTHON"
  print -u2 "Install it once on the build Mac with: brew install python@3.11"
  exit 1
fi

mkdir -p "$MACOS_DIR" "$BACKEND_DIR" "$VENDOR_DIR" "$PYTHON_DIR"
chmod -R u+w "$APP_DIR"
cp "$PROJECT_DIR/desktop/Info.plist" "$CONTENTS_DIR/Info.plist"
cp "$PROJECT_DIR/app.py" "$PROJECT_DIR/flex_service.py" "$PROJECT_DIR/ib_bridge.py" "$PROJECT_DIR/index.html" "$BACKEND_DIR/"

if [[ -n "${SOURCE_SITE_PACKAGES:-}" ]]; then
  SITE_PACKAGES="$SOURCE_SITE_PACKAGES"
elif [[ -d "$PROJECT_DIR/.venv/lib/python3.11/site-packages/fastapi" ]]; then
  SITE_PACKAGES="$PROJECT_DIR/.venv/lib/python3.11/site-packages"
else
  SITE_PACKAGES="$($BUILD_PYTHON -c 'import site; print(site.getsitepackages()[0])')"
fi

if [[ ! -d "$SITE_PACKAGES/fastapi" || ! -d "$SITE_PACKAGES/ib_insync" ]]; then
  print -u2 "Build dependencies are missing. Create .venv and install requirements.txt first."
  exit 1
fi

# Python is needed only on the build machine. The complete runtime and standard
# library are copied into the .app for machines that do not have Python installed.
ditto "$PYTHON_SOURCE" "$PYTHON_DIR"
# Homebrew's framework contains a symlink back to its global site-packages.
# It is both unnecessary and invalid once moved into the app bundle.
[[ -L "$PYTHON_DIR/lib/python3.11/site-packages" ]] && unlink "$PYTHON_DIR/lib/python3.11/site-packages"
# The GUI forwarding launcher is not used by the embedded server and retains a
# Homebrew-only load path. Move it out of the distributable bundle.
if [[ -d "$PYTHON_DIR/Resources/Python.app" ]]; then
  mv "$PYTHON_DIR/Resources/Python.app" "/private/tmp/AtlasPortfolio-PythonApp-$PPID-$RANDOM"
fi

# Homebrew's python3.11 is a Python.app forwarding launcher that is not safely
# relocatable. Build the standard CPython entry point against the copied runtime.
clang "$PROJECT_DIR/desktop/python_main.c" \
  -I "$PYTHON_DIR/include/python3.11" "$PYTHON_DIR/Python" \
  -o "$PYTHON_DIR/bin/python3.11"

for package in fastapi starlette pydantic pydantic_core uvicorn ib_insync eventkit anyio annotated_types annotated_doc typing_extensions typing_inspection click h11 nest_asyncio numpy; do
  for source in "$SITE_PACKAGES/$package" "$SITE_PACKAGES/$package.py" "$SITE_PACKAGES/${package}-"*.dist-info; do
    [[ -e "$source" ]] && cp -R "$source" "$VENDOR_DIR/"
  done
done
[[ -d "$SITE_PACKAGES/numpy.libs" ]] && cp -R "$SITE_PACKAGES/numpy.libs" "$VENDOR_DIR/"

# Repoint the copied interpreter and Homebrew-linked extension modules so the
# runtime has no dependency on /opt/homebrew on the destination Mac.
PYTHON_CELLAR_PATH="$(otool -L "$PYTHON_DIR/bin/python3.11" | awk '/Python.framework\/Versions\/3.11\/Python/{print $1; exit}')"
if [[ -n "$PYTHON_CELLAR_PATH" ]]; then
  install_name_tool -change "$PYTHON_CELLAR_PATH" "@executable_path/../Python" "$PYTHON_DIR/bin/python3.11"
fi
install_name_tool -id "@rpath/Python" "$PYTHON_DIR/Python"

mkdir -p "$PYTHON_DIR/lib/vendor"
typeset -A DYLIBS
DYLIBS=(
  libmpdec.4.dylib /opt/homebrew/opt/mpdecimal/lib/libmpdec.4.dylib
  libcrypto.3.dylib /opt/homebrew/opt/openssl@3/lib/libcrypto.3.dylib
  libssl.3.dylib /opt/homebrew/opt/openssl@3/lib/libssl.3.dylib
  libsqlite3.dylib /opt/homebrew/opt/sqlite/lib/libsqlite3.dylib
  liblzma.5.dylib /opt/homebrew/opt/xz/lib/liblzma.5.dylib
)
for name source in ${(kv)DYLIBS}; do
  if [[ -f "$source" ]]; then
    cp "$source" "$PYTHON_DIR/lib/vendor/$name"
    install_name_tool -id "@rpath/$name" "$PYTHON_DIR/lib/vendor/$name"
  fi
done

patch_homebrew_dependencies() {
  local binary="$1"
  local relative_root="$2"
  local dependency name
  while IFS= read -r dependency; do
    name="${dependency:t}"
    if [[ -f "$PYTHON_DIR/lib/vendor/$name" ]]; then
      install_name_tool -change "$dependency" "$relative_root/$name" "$binary"
    fi
  done < <(otool -L "$binary" | awk '$1 ~ /^\/opt\/homebrew\// {print $1}')
}

for library in "$PYTHON_DIR/lib/vendor/"*.dylib; do
  patch_homebrew_dependencies "$library" "@loader_path"
done

while IFS= read -r extension; do
  patch_homebrew_dependencies "$extension" "@loader_path/../../vendor"
done < <(find "$PYTHON_DIR/lib/python3.11/lib-dynload" -type f -name '*.so')

CLANG_MODULE_CACHE_PATH="$PROJECT_DIR/.module-cache" \
clang -fobjc-arc "$PROJECT_DIR/desktop/AtlasPortfolio.m" \
  -framework Cocoa -framework WebKit \
  -o "$MACOS_DIR/AtlasPortfolio"

# install_name_tool invalidates the copied Homebrew signatures. Re-sign every
# nested Mach-O before sealing the containing app so macOS can launch Python.
while IFS= read -r binary; do
  codesign --force --sign - "$binary" >/dev/null 2>&1
done < <(find "$PYTHON_DIR" "$VENDOR_DIR" -type f \( -name '*.so' -o -name '*.dylib' \))
codesign --force --sign - "$PYTHON_DIR/bin/python3.11" >/dev/null 2>&1
# The copied Python framework is itself a signed bundle. Seal it only after all
# extension modules have received their final signatures.
codesign --force --deep --sign - "$PYTHON_DIR" >/dev/null 2>&1
codesign --force --sign - "$MACOS_DIR/AtlasPortfolio" >/dev/null 2>&1
codesign --force --deep --sign - "$APP_DIR" >/dev/null 2>&1
codesign --verify --deep --strict "$APP_DIR"
"$PYTHON_DIR/bin/python3.11" -E -S -c 'import sqlite3, ssl, lzma; print("Bundled Python runtime OK")'
print "$APP_DIR"
