"""Запуск HomeLib как настольного приложения (macOS .app, двойной щелчок).

* база — в ~/Library/Application Support/HomeLib (на других ОС — ~/.homelib);
* если HomeLib уже запущен, просто открывает его в браузере;
* сервер работает, пока не нажать «Выход» в интерфейсе.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.request
import webbrowser

PORTS = range(8080, 8100)


def data_dir() -> str:
    if sys.platform == "darwin":
        path = os.path.expanduser("~/Library/Application Support/HomeLib")
    elif os.name == "nt":
        path = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "HomeLib")
    else:
        path = os.path.expanduser("~/.homelib")
    os.makedirs(path, exist_ok=True)
    return path


def log_path() -> str:
    if sys.platform == "darwin":
        folder = os.path.expanduser("~/Library/Logs")
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, "HomeLib.log")
    return os.path.join(data_dir(), "homelib.log")


def _running_on(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.5) as r:
            return json.load(r).get("app") == "homelib"
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    from .server import create_server

    db_path = os.environ.get("HOMELIB_DB") or os.path.join(data_dir(), "library.db")
    for port in PORTS:
        if _running_on(port):
            webbrowser.open(f"http://localhost:{port}/")
            return 0
    if getattr(sys, "frozen", False) and os.environ.get("HOMELIB_CHILD") != "1":
        # Собранное приложение: сервер уходит в фон, а сам запуск сразу завершается —
        # тогда повторный двойной щелчок по HomeLib.app снова откроет браузер.
        import subprocess
        log = open(log_path(), "ab")
        subprocess.Popen([sys.executable], env=dict(os.environ, HOMELIB_CHILD="1"),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        return 0
    httpd = None
    for port in PORTS:
        try:
            httpd = create_server(db_path, "127.0.0.1", port)
            break
        except OSError:
            continue
    if httpd is None:
        print("Не удалось найти свободный порт 8080–8099", file=sys.stderr)
        return 1
    url = f"http://localhost:{httpd.server_address[1]}/"
    print(f"HomeLib: {url}  (база: {db_path})")
    if not os.environ.get("HOMELIB_NO_BROWSER"):
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
