"""Собирает «лёгкий» HomeLib.app: обёртка над системным Python 3 (не нужен Mac для сборки).

    python packaging/macos/build_lite_app.py dist/

Результат: dist/HomeLib-macOS-lite.zip с HomeLib.app внутри.
Для работы на Mac нужен python3 ≥ 3.9 (Homebrew, python.org или Xcode Command Line Tools).
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)

from make_icon import main as make_icon  # noqa: E402
from homelib import __version__  # noqa: E402

LAUNCHER = r"""#!/bin/bash
# HomeLib — запуск сервера в фоне и открытие браузера.
RES="$(cd "$(dirname "$0")/../Resources" && pwd)"
LOG="$HOME/Library/Logs/HomeLib.log"
mkdir -p "$HOME/Library/Logs"

find_python() {
  for p in /opt/homebrew/bin/python3 /usr/local/bin/python3 \
           /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
           "$HOME/.pyenv/shims/python3"; do
    if [ -x "$p" ] && "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
      echo "$p"; return 0
    fi
  done
  # системный python3 из Command Line Tools (без них /usr/bin/python3 — заглушка)
  if xcode-select -p >/dev/null 2>&1 && /usr/bin/python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
    echo /usr/bin/python3; return 0
  fi
  return 1
}

PY="$(find_python)"
if [ -z "$PY" ]; then
  xcode-select --install >/dev/null 2>&1
  osascript -e 'display dialog "Для работы HomeLib нужен Python 3.\n\nmacOS сейчас предложит установить «Инструменты командной строки» — согласитесь, дождитесь окончания установки и снова запустите HomeLib.\n\nЛибо установите Python с python.org." with title "HomeLib" buttons {"OK"} default button 1 with icon caution' >/dev/null 2>&1
  exit 1
fi

cd "$RES"
export PYTHONDONTWRITEBYTECODE=1
nohup "$PY" -m homelib.app >>"$LOG" 2>&1 &
exit 0
"""

PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>HomeLib</string>
  <key>CFBundleDisplayName</key><string>HomeLib</string>
  <key>CFBundleIdentifier</key><string>io.github.homelib</string>
  <key>CFBundleVersion</key><string>{version}</string>
  <key>CFBundleShortVersionString</key><string>{version}</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>HomeLib</string>
  <key>CFBundleIconFile</key><string>HomeLib</string>
  <key>LSMinimumSystemVersion</key><string>10.13</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
"""


def build(out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    tmp = tempfile.mkdtemp()
    try:
        app = os.path.join(tmp, "HomeLib.app", "Contents")
        os.makedirs(os.path.join(app, "MacOS"))
        res = os.path.join(app, "Resources")
        shutil.copytree(os.path.join(ROOT, "homelib"), os.path.join(res, "homelib"),
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        make_icon(res)
        os.remove(os.path.join(res, "HomeLib.png"))
        with open(os.path.join(app, "MacOS", "HomeLib"), "w", newline="\n") as fh:
            fh.write(LAUNCHER)
        with open(os.path.join(app, "Info.plist"), "w") as fh:
            fh.write(PLIST.format(version=__version__))

        out = os.path.join(out_dir, "HomeLib-macOS-lite.zip")
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for folder, dirs, files in os.walk(tmp):
                dirs.sort()
                for name in [*dirs, *sorted(files)]:
                    full = os.path.join(folder, name)
                    rel = os.path.relpath(full, tmp)
                    is_dir = os.path.isdir(full)
                    executable = rel.endswith(os.path.join("MacOS", "HomeLib"))
                    info = zipfile.ZipInfo(rel + ("/" if is_dir else ""), time.localtime()[:6])
                    mode = 0o40755 if is_dir else (0o100755 if executable else 0o100644)
                    info.external_attr = (mode << 16) | (0x10 if is_dir else 0)
                    info.create_system = 3  # unix — чтобы macOS сохранила права
                    if is_dir:
                        zf.writestr(info, b"")
                    else:
                        info.compress_type = zipfile.ZIP_DEFLATED
                        with open(full, "rb") as fh:
                            zf.writestr(info, fh.read())
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    print(build(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "dist")))
