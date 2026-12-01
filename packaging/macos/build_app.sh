#!/bin/bash
# Сборка автономного HomeLib.app и HomeLib-<версия>-<arch>.dmg. Запускать на Mac:
#     ./packaging/macos/build_app.sh
# Нужен python3 (3.9+). PyInstaller ставится во временное окружение автоматически.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
HERE="$ROOT/packaging/macos"
BUILD="$ROOT/build/macos"
DIST="$ROOT/dist"
ARCH="$(uname -m)"
VERSION="$(cd "$ROOT" && python3 -c 'import homelib; print(homelib.__version__)')"
PY="${PYTHON:-python3}"

rm -rf "$BUILD" "$DIST/HomeLib.app"
mkdir -p "$BUILD" "$DIST"

"$PY" -m venv "$BUILD/venv"
"$BUILD/venv/bin/pip" install --quiet --upgrade pip pyinstaller

"$PY" "$HERE/make_icon.py" "$BUILD"

cd "$ROOT"
"$BUILD/venv/bin/pyinstaller" --noconfirm --clean --windowed \
  --name HomeLib \
  --icon "$BUILD/HomeLib.icns" \
  --osx-bundle-identifier io.github.homelib \
  --paths "$ROOT" \
  --hidden-import homelib.server \
  --add-data "$ROOT/homelib/static:homelib/static" \
  --distpath "$DIST" --workpath "$BUILD/work" --specpath "$BUILD" \
  "$HERE/run_homelib.py"

PLIST="$DIST/HomeLib.app/Contents/Info.plist"
plist_set() {  # plist_set ключ тип значение — задать или добавить
  /usr/libexec/PlistBuddy -c "Set :$1 $3" "$PLIST" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :$1 $2 $3" "$PLIST"
}
plist_set LSUIElement bool true
plist_set CFBundleShortVersionString string "$VERSION"
plist_set CFBundleVersion string "$VERSION"
plist_set CFBundleDisplayName string HomeLib
# После правки Info.plist подпись нужно обновить (ad-hoc, без сертификата разработчика).
codesign --force --deep --sign - "$DIST/HomeLib.app"

# Проверка: приложение стартует и отвечает.
HOMELIB_DB="$BUILD/smoke.db" HOMELIB_CHILD=1 HOMELIB_NO_BROWSER=1 \
  "$DIST/HomeLib.app/Contents/MacOS/HomeLib" &
PID=$!
for i in $(seq 1 30); do
  if curl -fs http://127.0.0.1:8080/api/ping >/dev/null; then break; fi
  sleep 1
done
curl -fs http://127.0.0.1:8080/api/ping
curl -fs http://127.0.0.1:8080/ | grep -q HomeLib
kill $PID
echo
echo "Проверка запуска пройдена"

DMG="$DIST/HomeLib-$VERSION-macOS-$ARCH.dmg"
STAGE="$BUILD/dmg"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
cp -R "$DIST/HomeLib.app" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname HomeLib -srcfolder "$STAGE" -ov -format UDZO "$DMG"
echo "Готово: $DMG"
