#!/bin/bash
# Сборка автономного HomeLib.app и HomeLib-<версия>-<arch>.dmg. Запускать на Mac:
#     ./packaging/macos/build_app.sh
# Нужен python3 (3.9+). PyInstaller и pywebview ставятся во временное окружение автоматически.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
HERE="$ROOT/packaging/macos"
BUILD="$ROOT/build/macos"
DIST="$ROOT/dist"
ARCH="$(uname -m)"
TARGET_ARCH="${TARGET_ARCH:-}"   # universal2 — приложение для Apple Silicon и Intel сразу
[ "$TARGET_ARCH" = "universal2" ] && ARCH=universal
VERSION="$(cd "$ROOT" && python3 -c 'import homelib; print(homelib.__version__)')"
PY="${PYTHON:-python3}"

rm -rf "$BUILD" "$DIST/HomeLib.app"
mkdir -p "$BUILD" "$DIST"

"$PY" -m venv "$BUILD/venv"
"$BUILD/venv/bin/pip" install --quiet --upgrade pip pyinstaller "pywebview==6.2.1"

cp "$HERE/HomeLib.icns" "$BUILD/HomeLib.icns"   # иконка: packaging/macos/icon_from_image.py

cd "$ROOT"
"$BUILD/venv/bin/pyinstaller" --noconfirm --clean --windowed \
  --name HomeLib \
  --icon "$BUILD/HomeLib.icns" \
  --osx-bundle-identifier io.github.homelib \
  --paths "$ROOT" \
  --hidden-import homelib.server \
  --hidden-import webview.platforms.cocoa \
  --add-data "$ROOT/homelib/static:homelib/static" \
  ${TARGET_ARCH:+--target-arch "$TARGET_ARCH"} \
  --distpath "$DIST" --workpath "$BUILD/work" --specpath "$BUILD" \
  "$HERE/run_homelib.py"

PLIST="$DIST/HomeLib.app/Contents/Info.plist"
plist_set() {  # plist_set ключ тип значение — задать или добавить
  /usr/libexec/PlistBuddy -c "Set :$1 $3" "$PLIST" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :$1 $2 $3" "$PLIST"
}
plist_set CFBundleShortVersionString string "$VERSION"
plist_set CFBundleVersion string "$VERSION"
plist_set CFBundleDisplayName string HomeLib
# После правки Info.plist подпись нужно обновить (ad-hoc, без сертификата разработчика).
codesign --force --deep --sign - "$DIST/HomeLib.app"

# Проверка 1: окно приложения. Готовим тестовую библиотеку, запускаем HomeLib в режиме
# самопроверки — он открывает окно, прокликивает интерфейс, делает скриншоты и закрывается.
SAMPLE_DB="$(cd "$ROOT" && "$PY" -c 'import sys; sys.path.insert(0, "."); \
from tests.test_homelib import LibraryTest as T; T.setUpClass(); T.httpd.shutdown(); print(T.lib.db_path)')"
rm -f "$BUILD/smoke.json"
HOMELIB_DB="$SAMPLE_DB" HOMELIB_SMOKE="$BUILD/smoke" "$DIST/HomeLib.app/Contents/MacOS/HomeLib" &
PID=$!
for i in $(seq 1 300); do
  kill -0 $PID 2>/dev/null || break
  sleep 1
done
kill $PID 2>/dev/null || true
echo "Результат самопроверки окна:"
cat "$BUILD/smoke.json"
echo
"$PY" - "$BUILD/smoke.json" <<'PYEOF'
import json, sys
r = json.load(open(sys.argv[1]))
assert "error" not in r, r
assert r["pywebview"] and r["desktop"], r
assert r["rows"] > 0 and r["details"], r
assert r["pick"] and not r["quit"], r
PYEOF
for f in "$BUILD"/smoke-*.png; do
  [ -f "$f" ] && cp "$f" "$DIST/ci-screenshot-$ARCH-$(basename "$f" | sed 's/^smoke-//')"
done

# Проверка 2: режим браузера (HOMELIB_BROWSER=1).
HOMELIB_DB="$BUILD/smoke.db" HOMELIB_BROWSER=1 HOMELIB_CHILD=1 HOMELIB_NO_BROWSER=1 \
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
echo "Проверки запуска пройдены"

DMG="$DIST/HomeLib-$VERSION-macOS-$ARCH.dmg"
STAGE="$BUILD/dmg"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
cp -R "$DIST/HomeLib.app" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname HomeLib -srcfolder "$STAGE" -ov -format UDZO "$DMG"
echo "Готово: $DMG"
