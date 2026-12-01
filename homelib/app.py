"""Запуск HomeLib как настольного приложения.

Если установлен pywebview (в собранном HomeLib.app он есть всегда), интерфейс открывается
в собственном окне на системном движке (macOS — WebKit, Windows — Edge WebView2,
Linux — GTK/Qt): значок в Dock, меню, системные диалоги открытия и сохранения файлов.
Без pywebview — прежний режим: фоновый сервер и вкладка браузера.

* база — в ~/Library/Application Support/HomeLib (Windows — %APPDATA%\\HomeLib, Linux — ~/.homelib);
* HOMELIB_BROWSER=1 — принудительно режим браузера.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

PORTS = range(8080, 8100)          # режим браузера
DESKTOP_PORTS = range(47310, 47330)  # окно приложения (постоянный порт — сохраняются настройки)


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


def db_path() -> str:
    return os.environ.get("HOMELIB_DB") or os.path.join(data_dir(), "library.db")


def _running_on(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.5) as r:
            return json.load(r).get("app") == "homelib"
    except Exception:  # noqa: BLE001
        return False


def _bind(ports, **kwargs):
    from .server import create_server

    for port in ports:
        try:
            return create_server(db_path(), "127.0.0.1", port, **kwargs)
        except OSError:
            continue
    raise SystemExit(f"Не удалось найти свободный порт {ports.start}–{ports.stop - 1}")


# --------------------------------------------------------------------- окно приложения
class DesktopApi:
    """Методы, доступные из JavaScript как window.pywebview.api.*

    Атрибуты с «_» pywebview в JavaScript не передаёт.
    """

    def __init__(self, httpd, base_url: str):
        self._httpd = httpd
        self._lib = httpd.lib
        self._base = base_url
        self._readers: dict[int, object] = {}

    @staticmethod
    def _window():
        import webview
        return webview.active_window() or webview.windows[0]

    def pick(self, kind: str = "file") -> str:
        import webview
        if kind == "folder":
            res = self._window().create_file_dialog(webview.FileDialog.FOLDER)
        elif kind == "torrent":
            res = self._window().create_file_dialog(
                webview.FileDialog.OPEN, file_types=("Торрент (*.torrent)", "Все файлы (*.*)"))
        else:
            res = self._window().create_file_dialog(
                webview.FileDialog.OPEN, file_types=("Индекс библиотеки (*.inpx)", "Все файлы (*.*)"))
        return _first(res)

    def save_book(self, book_id, fmt: str = "") -> str:
        import webview
        from .server import book_payload
        book = self._lib.book(int(book_id))
        if not book:
            raise ValueError("Книга не найдена")
        data, name, _ = book_payload(self._lib, book, fmt or "")
        res = self._window().create_file_dialog(
            webview.FileDialog.SAVE, directory=os.path.expanduser("~/Downloads"), save_filename=name)
        path = _first(res)
        if not path:
            return ""
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def reveal(self, path: str) -> None:
        """Показать файл в Finder / Проводнике."""
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        elif os.name == "nt":
            subprocess.Popen(["explorer", "/select,", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])

    def open_reader(self, book_id) -> None:
        import webview
        book_id = int(book_id)
        book = self._lib.book(book_id)
        if not book:
            raise ValueError("Книга не найдена")
        if book["ext"] != "fb2":
            raise ValueError("Читать в приложении можно только FB2 — эту книгу можно сохранить")
        win = self._readers.get(book_id)
        if win is not None and win in webview.windows:
            win.show()
            return
        title = f"{book['title']} — {book['authors'].split(',')[0]}" if book.get("authors") else book["title"]
        win = webview.create_window(title, f"{self._base}api/books/{book_id}/read", js_api=self,
                                    width=900, height=1000, min_size=(480, 400), text_select=True)
        self._readers[book_id] = win

    def open_external(self, url: str) -> None:
        if url.startswith(("http://", "https://")):
            webbrowser.open(url)


def _first(res) -> str:
    if not res:
        return ""
    return res if isinstance(res, str) else str(res[0])


def _menu(api: DesktopApi):
    from webview.menu import Menu, MenuAction, MenuSeparator

    def js(code):
        return lambda: api._window().evaluate_js(code)

    return [
        Menu("Библиотека", [
            MenuAction("Коллекции…", js("document.getElementById('btn-collections').click()")),
            MenuSeparator(),
            MenuAction("Авторы", js("document.querySelector('[data-tab=authors]').click()")),
            MenuAction("Серии", js("document.querySelector('[data-tab=series]').click()")),
            MenuAction("Жанры", js("document.querySelector('[data-tab=genres]').click()")),
            MenuAction("Поиск", js("document.querySelector('[data-tab=search]').click()")),
            MenuAction("Избранное", js("document.querySelector('[data-tab=favorites]').click()")),
        ]),
    ]


def _smoke(window, api: DesktopApi, out: str) -> None:
    """Самопроверка для CI: прокликать интерфейс, сохранить результат и скриншоты, выйти."""
    import webview

    def shot(name):
        if sys.platform == "darwin":
            subprocess.run(["screencapture", "-x", f"{out}-{name}.png"], check=False)

    def wait(cond: str, timeout: float = 30) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if window.evaluate_js(f"!!({cond})"):
                return True
            time.sleep(0.3)
        return False

    try:
        # Первый запуск на медленной машине CI может занимать больше стандартных 20 с.
        if not window.events.shown.wait(120) or not window.events.loaded.wait(60):
            raise RuntimeError("окно не появилось за 3 минуты")
        wait("window.pywebview && document.body.classList.contains('desktop')", 60)
        wait("document.querySelector('#side-list .item')")
        window.evaluate_js("document.querySelector('#side-list .item').click()")
        wait("document.querySelector('#books tbody tr[data-id]')")
        window.evaluate_js("document.querySelector('#books tbody tr[data-id]').click()")
        wait("document.querySelector('#details h2')")
        time.sleep(1)
        result = window.evaluate_js(
            "JSON.stringify({brand: document.querySelector('.brand').textContent,"
            " rows: document.querySelectorAll('#books tbody tr[data-id]').length,"
            " details: (document.querySelector('#details h2') || {}).textContent || '',"
            " pywebview: !!window.pywebview, desktop: document.body.classList.contains('desktop'),"
            " pick: !document.querySelector('.pick').hidden, quit: !document.getElementById('btn-quit').hidden})")
        shot("main")
        books = api._lib.books(api._lib.collections()[0]["id"], limit=100)["items"]
        api.open_reader(next(b["id"] for b in books if b["ext"] == "fb2"))
        time.sleep(3)
        shot("reader")
        with open(out + ".json", "w", encoding="utf-8") as fh:
            fh.write(result if isinstance(result, str) else json.dumps(result))
    except Exception as exc:  # noqa: BLE001
        with open(out + ".json", "w", encoding="utf-8") as fh:
            json.dump({"error": repr(exc)}, fh)
    finally:
        for w in list(webview.windows):
            w.destroy()


def run_desktop() -> int:
    import webview

    if getattr(sys, "frozen", False):
        log = open(log_path(), "a", buffering=1, encoding="utf-8")
        sys.stdout = sys.stderr = log
    httpd = _bind(DESKTOP_PORTS, desktop=True)
    base = f"http://127.0.0.1:{httpd.server_address[1]}/"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"HomeLib (окно): {base}  база: {db_path()}", flush=True)

    api = DesktopApi(httpd, base)
    window = webview.create_window("HomeLib", base, js_api=api, width=1400, height=900,
                                   min_size=(900, 560), text_select=True,
                                   background_color="#F5F4ED")
    storage = os.path.join(data_dir(), "webview")
    os.makedirs(storage, exist_ok=True)
    smoke = os.environ.get("HOMELIB_SMOKE")
    kwargs = dict(private_mode=False, storage_path=storage, menu=_menu(api))
    if smoke:
        webview.start(_smoke, (window, api, smoke), **kwargs)
    else:
        webview.start(**kwargs)
    httpd.shutdown()
    httpd.server_close()
    return 0


# ----------------------------------------------------------------------- режим браузера
def run_browser() -> int:
    for port in PORTS:
        if _running_on(port):
            webbrowser.open(f"http://localhost:{port}/")
            return 0
    if getattr(sys, "frozen", False) and os.environ.get("HOMELIB_CHILD") != "1":
        # Сервер уходит в фон, запуск сразу завершается — повторный запуск откроет браузер.
        log = open(log_path(), "ab")
        subprocess.Popen([sys.executable], env=dict(os.environ, HOMELIB_CHILD="1"),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        return 0
    httpd = _bind(PORTS)
    url = f"http://localhost:{httpd.server_address[1]}/"
    print(f"HomeLib: {url}  (база: {db_path()})")
    if not os.environ.get("HOMELIB_NO_BROWSER"):
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main() -> int:
    if not os.environ.get("HOMELIB_BROWSER"):
        try:
            import webview  # noqa: F401
        except ImportError:
            pass
        else:
            return run_desktop()
    return run_browser()


if __name__ == "__main__":
    sys.exit(main())
