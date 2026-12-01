"""Локальный веб-сервер: JSON API для интерфейса, OPDS, отдача книг."""
from __future__ import annotations

import io
import json
import mimetypes
import os
import re
import socketserver
import subprocess
import sys
import threading
import traceback
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, quote, urlsplit

from . import fb2, opds
from .bt import TorrentError
from .db import Library

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


class ImportState:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.count = 0
        self.message = ""
        self.error = ""

    def snapshot(self) -> dict:
        with self.lock:
            return {"running": self.running, "count": self.count,
                    "message": self.message, "error": self.error}


def safe_filename(name: str, limit: int = 150) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" .")
    return name[:limit] or "book"


def book_filename(book: dict) -> str:
    parts = []
    if book.get("authors"):
        parts.append(book["authors"].split(",")[0].strip())
    if book.get("series"):
        parts.append(book["series"] + (f" {book['serno']}" if book.get("serno") else ""))
    parts.append(book["title"])
    return safe_filename(" - ".join(parts))


def pick_path(kind: str) -> str:
    """Системный диалог выбора файла/папки (macOS). Пустая строка — отмена."""
    if sys.platform != "darwin":
        return ""
    if kind == "folder":
        script = 'POSIX path of (choose folder with prompt "Папка с zip-архивами книг")'
    elif kind == "torrent":
        script = 'POSIX path of (choose file with prompt "Выберите .torrent файл библиотеки")'
    else:
        script = 'POSIX path of (choose file with prompt "Выберите файл INPX")'
    try:
        out = subprocess.run(["osascript", "-e", "activate", "-e", script],
                             capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


class BookNotFound(Exception):
    pass


def book_payload(lib: Library, book: dict, fmt: str = "") -> tuple[bytes, str, str]:
    """(данные, имя файла, MIME) для скачивания книги как есть или в zip."""
    data = read_book(lib, book)
    inner_name = f"{book_filename(book)}.{book['ext']}"
    if fmt == "zip":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(inner_name, data)
        return buf.getvalue(), inner_name + ".zip", "application/zip"
    return data, inner_name, opds.MIME.get(book["ext"], "application/octet-stream")


_names_cache: dict[str, tuple[float, set[str]]] = {}
_names_lock = threading.Lock()


def archive_has(archive: str, inner: str) -> bool:
    """Есть ли файл в архиве (список имён кешируется по времени изменения)."""
    try:
        mtime = os.path.getmtime(archive)
    except OSError:
        return False
    with _names_lock:
        cached = _names_cache.get(archive)
    if not cached or cached[0] != mtime:
        try:
            with zipfile.ZipFile(archive) as zf:
                names = {n.lower() for n in zf.namelist()}
        except (OSError, zipfile.BadZipFile):
            return False
        cached = (mtime, names)
        with _names_lock:
            if len(_names_cache) > 256:
                _names_cache.clear()
            _names_cache[archive] = cached
    return inner.lower() in cached[1]


def torrent_of(lib: Library, book: dict) -> str | None:
    """info_hash раздачи, если книга из торрент-коллекции."""
    coll = lib.collection(book["collection_id"])
    return coll.get("torrent_hash") if coll else None


def read_book(lib: Library, book: dict) -> bytes:
    th = torrent_of(lib, book)
    if th:
        manager = getattr(lib, "torrents", None)
        if manager is None:
            raise BookNotFound("Торрент-режим не запущен")
        try:
            return manager.read_book(th, book["folder"], f"{book['file']}.{book['ext']}")
        except KeyError:
            raise BookNotFound(f"Файл {book['file']}.{book['ext']} не найден в {book['folder']}") from None
    archive, inner = lib.book_path(book)
    if not os.path.isfile(archive):
        raise BookNotFound(f"Не найден архив {archive}")
    with zipfile.ZipFile(archive) as zf:
        try:
            return zf.read(inner)
        except KeyError:
            # Регистр имени внутри архива может отличаться.
            for name in zf.namelist():
                if name.lower() == inner.lower():
                    return zf.read(name)
    raise BookNotFound(f"Файл {inner} не найден в {archive}")


def make_handler(lib: Library, state: ImportState, allow_remote_admin: bool,
                 desktop: bool = False):
    class Handler(BaseHTTPRequestHandler):
        server_version = "HomeLib/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # тише
            pass

        # ---------------------------------------------------------- helpers
        def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, data, status: int = 200):
            self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", {"Cache-Control": "no-store"})

        def _error(self, status: int, message: str):
            self._json({"error": message}, status)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def _is_local(self) -> bool:
            return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _book(self, book_id: str) -> dict:
            book = lib.book(int(book_id))
            if not book:
                raise BookNotFound("Книга не найдена")
            return book

        # ---------------------------------------------------------- routing
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_DELETE(self):
            self._dispatch("DELETE")

        def _dispatch(self, method: str):
            url = urlsplit(self.path)
            path = url.path
            query = dict(parse_qsl(url.query))
            try:
                if method != "GET" and not (self._is_local() or allow_remote_admin):
                    return self._error(403, "Изменения разрешены только с этого компьютера")
                if path.startswith("/api/"):
                    return self._api(method, path, query)
                if path == "/opds/opensearch.xml":
                    return self._send(200, opds.opensearch().encode(), "application/opensearchdescription+xml")
                if path == "/opds" or path.startswith("/opds/"):
                    xml = opds.handle(lib, path, query)
                    if xml is None:
                        return self._error(404, "Not found")
                    return self._send(200, xml.encode("utf-8"), "application/atom+xml; charset=utf-8")
                return self._static(path)
            except BookNotFound as exc:
                self._error(404, str(exc))
            except TorrentError as exc:
                self._error(503, f"Не удалось получить книгу из торрента: {exc}")
            except (ValueError, KeyError) as exc:
                self._error(400, f"Неверный запрос: {exc}")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc()
                self._error(500, f"{type(exc).__name__}: {exc}")

        def _static(self, path: str):
            if path in ("/", ""):
                path = "/index.html"
            full = os.path.realpath(os.path.join(STATIC_DIR, path.lstrip("/")))
            if not full.startswith(os.path.realpath(STATIC_DIR) + os.sep) or not os.path.isfile(full):
                return self._error(404, "Not found")
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            with open(full, "rb") as fh:
                self._send(200, fh.read(), ctype, {"Cache-Control": "no-cache"})

        def _api(self, method: str, path: str, q: dict):
            parts = [p for p in path.split("/") if p][1:]  # без "api"
            if parts == ["collections"]:
                if method == "GET":
                    return self._json(lib.collections())
                if method == "POST":
                    return self._start_import(self._body())
            if parts == ["import-status"]:
                return self._json(state.snapshot())
            manager = getattr(lib, "torrents", None)
            if parts == ["torrents"] and manager:
                if method == "GET":
                    return self._json(manager.status())
                if method == "POST":
                    source = (self._body().get("source") or "").strip()
                    if not source:
                        return self._error(400, "Укажите .torrent файл или magnet-ссылку")
                    try:
                        return self._json({"info_hash": manager.add(source)})
                    except (OSError, ValueError) as exc:
                        return self._error(400, f"Не удалось добавить торрент: {exc}")
            if len(parts) == 2 and parts[0] == "torrents" and method == "DELETE" and manager:
                manager.remove(parts[1])
                return self._json({"ok": True})
            if parts == ["prefetch"] and method == "POST" and manager:
                manager.prefetch([int(i) for i in self._body().get("ids", [])])
                return self._json({"ok": True})
            if parts == ["ping"]:
                return self._json({"app": "homelib", "can_pick": sys.platform == "darwin",
                                   "local": self._is_local(), "desktop": desktop})
            if parts == ["pick"] and method == "POST":
                return self._json({"path": pick_path(self._body().get("kind", "file"))})
            if parts == ["shutdown"] and method == "POST":
                self._json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return None
            if len(parts) == 2 and parts[0] == "collections" and method == "DELETE":
                lib.delete_collection(int(parts[1]))
                return self._json({"ok": True})

            if len(parts) == 3 and parts[0] == "c":
                coll = int(parts[1])
                what = parts[2]
                limit = min(int(q.get("limit", 200)), 2000)
                offset = int(q.get("offset", 0))
                if what == "letters":
                    return self._json(lib.letters(coll, q.get("kind", "authors")))
                if what == "authors":
                    return self._json(lib.authors(coll, q.get("letter", ""), q.get("q", ""), limit, offset))
                if what == "series":
                    return self._json(lib.series(coll, q.get("letter", ""), q.get("q", ""), limit, offset))
                if what == "genres":
                    return self._json(lib.genres(coll))
                if what == "descriptions" and manager:
                    if method == "POST":
                        manager.describe_all(coll)
                    elif method == "DELETE":
                        manager.describe_stop(coll)
                    return self._json(manager.describe_status(coll))
                if what == "languages":
                    return self._json(lib.languages(coll))
                if what == "books":
                    return self._json(lib.books(
                        coll,
                        author=int(q["author"]) if q.get("author") else None,
                        series=int(q["series"]) if q.get("series") else None,
                        genre=q.get("genre") or None,
                        query=q.get("q", ""),
                        title=q.get("title", ""),
                        author_name=q.get("author_name", ""),
                        favorites=q.get("favorites") == "1",
                        lang=q.get("lang", ""),
                        show_deleted=q.get("deleted") == "1",
                        sort=q.get("sort", ""),
                        limit=limit, offset=offset))

            if len(parts) >= 2 and parts[0] == "books":
                book = self._book(parts[1])
                action = parts[2] if len(parts) > 2 else ""
                if action == "" and method == "GET":
                    return self._book_info(book, q.get("fetch") == "1")
                if action == "favorite" and method == "POST":
                    lib.set_favorite(book["id"], bool(self._body().get("value")))
                    return self._json({"ok": True})
                if action == "cover":
                    return self._cover(book)
                if action == "download":
                    return self._download(book, q.get("fmt", ""))
                if action == "read":
                    return self._read(book)
            return self._error(404, "Not found")

        # ---------------------------------------------------------- actions
        def _start_import(self, body: dict):
            inpx = (body.get("inpx") or "").strip().strip('"')
            lib_dir = (body.get("lib_dir") or "").strip().strip('"') or None
            if not inpx or not os.path.isfile(inpx):
                return self._error(400, f"Файл не найден: {inpx}")
            if lib_dir and not os.path.isdir(lib_dir):
                return self._error(400, f"Папка не найдена: {lib_dir}")
            with state.lock:
                if state.running:
                    return self._error(409, "Импорт уже выполняется")
                state.running, state.count, state.error = True, 0, ""
                state.message = f"Импорт {os.path.basename(inpx)}…"

            def progress(n):
                with state.lock:
                    state.count = n

            def worker():
                try:
                    lib.import_inpx(inpx, lib_dir, progress)
                    with state.lock:
                        state.message = f"Импорт завершён: {state.count} книг"
                except Exception as exc:  # noqa: BLE001
                    traceback.print_exc()
                    with state.lock:
                        state.error = f"Ошибка импорта: {exc}"
                finally:
                    with state.lock:
                        state.running = False

            threading.Thread(target=worker, daemon=True).start()
            return self._json({"ok": True})

        def _book_info(self, book: dict, fetch: bool = False):
            book["file_name"] = book_filename(book) + "." + book["ext"]
            archive, inner = lib.book_path(book)
            th = torrent_of(lib, book)
            manager = getattr(lib, "torrents", None)
            if th:
                book["torrent"] = True
                book["archive"] = book["folder"]
                book["available"] = bool(manager and manager.archive(th, book["folder"]))
                book["cached"] = bool(book["available"] and manager.is_cached(th, book["folder"], inner))
                load = book["cached"]
                if not load and book["ext"] == "fb2" and book["available"]:
                    # Книга не скачана: описание — из базы или блоками по 16 КБ (без обложки).
                    desc = lib.get_description(book)
                    if desc is None and fetch:
                        try:
                            desc = manager.book_description(book, th)
                        except TorrentError as exc:
                            book["torrent_error"] = str(exc)
                    if desc is not None:
                        book.update({k: v for k, v in desc.items() if k != "missing"})
                        book["preview"] = True
                    else:
                        book["need_description"] = True
            else:
                book["archive"] = archive
                book["available"] = archive_has(archive, inner)
                load = True
            if book["ext"] == "fb2" and book["available"] and load:
                try:
                    meta = fb2.description(read_book(lib, book))
                    book["has_cover"] = bool(meta.pop("cover", None))
                    book.update(meta)
                    if th:
                        book["cached"] = True
                except BookNotFound:
                    book["available"] = False
                except TorrentError as exc:
                    book["torrent_error"] = str(exc)
                except Exception as exc:  # noqa: BLE001 — битый fb2
                    book["parse_error"] = str(exc)
            self._json(book)

        def _cover(self, book: dict):
            cover = fb2.cover_bytes(read_book(lib, book)) if book["ext"] == "fb2" else None
            if not cover:
                return self._error(404, "Нет обложки")
            self._send(200, cover[1], cover[0], {"Cache-Control": "max-age=86400"})

        def _download(self, book: dict, fmt: str):
            data, out_name, ctype = book_payload(lib, book, fmt)
            ascii_name = out_name.encode("ascii", "replace").decode().replace("?", "_").replace('"', "")
            disp = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(out_name)}"
            self._send(200, data, ctype, {"Content-Disposition": disp})

        def _read(self, book: dict):
            if book["ext"] != "fb2":
                return self._error(415, "Чтение в браузере доступно только для FB2")
            doc = fb2.to_html(read_book(lib, book))
            with open(os.path.join(STATIC_DIR, "reader.html"), encoding="utf-8") as fh:
                page = fh.read()
            from html import escape
            title = escape(doc["title"] or book["title"])
            page = (page.replace("{{TITLE}}", title)
                        .replace("{{AUTHORS}}", escape(", ".join(doc["authors"]) or book.get("authors") or ""))
                        .replace("{{BOOK_ID}}", str(book["id"]))
                        .replace("{{BODY}}", doc["html"]))
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

    return Handler


class LocalHTTPServer(ThreadingHTTPServer):
    """Без socket.getfqdn() при старте: на macOS этот DNS/mDNS-запрос вызывает
    системный вопрос «Разрешить поиск устройств в локальной сети?»."""

    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


def create_server(db_path: str, host: str = "127.0.0.1", port: int = 8080,
                  allow_remote_admin: bool = False, desktop: bool = False) -> ThreadingHTTPServer:
    lib = Library(db_path)
    from .torrents import TorrentManager
    TorrentManager(lib, os.path.join(os.path.dirname(os.path.abspath(db_path)), "torrents"))
    httpd = LocalHTTPServer((host, port),
                                make_handler(lib, ImportState(), allow_remote_admin, desktop))
    httpd.lib = lib  # type: ignore[attr-defined]
    httpd.daemon_threads = True
    return httpd


def serve(db_path: str, host: str = "127.0.0.1", port: int = 8080,
          allow_remote_admin: bool = False) -> None:
    httpd = create_server(db_path, host, port, allow_remote_admin)
    shown = "localhost" if host in ("127.0.0.1", "0.0.0.0", "") else host
    print(f"HomeLib запущен: http://{shown}:{port}/   (OPDS: http://{shown}:{port}/opds)")
    print("Остановить: Ctrl+C")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлено.")
    finally:
        httpd.server_close()
