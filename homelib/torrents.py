"""Библиотеки из торрентов: каталог (INPX) скачивается сразу, книги — по требованию.

Как это работает:
  1. добавляем .torrent или magnet-ссылку на раздачу, где лежат INPX и zip-архивы;
  2. скачиваются только куски с файлом .inpx, и он импортируется как обычная коллекция;
  3. при открытии книги читаются конец нужного zip-архива (оглавление) и куски с самой
     книгой — остальные гигабайты архива не скачиваются;
  4. при добавлении новой версии той же раздачи коллекция обновляется, избранное
     сохраняется, а уже скачанные книги неизменившихся архивов читаются из кэша
     прежней версии (файлы сопоставляются по пути и размеру).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import io
import struct
import os
import threading
import time
import traceback
import urllib.request
import zipfile
import zlib

from .bt import PieceStore, TorrentError, TorrentSession
from .bt.dht import DHT
from .bt.metainfo import FileEntry, Metainfo, parse_magnet
from . import fb2
from .db import Library

FETCH_TIMEOUT = 240      # сек. на получение кусков книги
META_TIMEOUT = 900       # сек. на метаданные по magnet-ссылке
DESCRIBE_TRAFFIC = 24 * 1024   # примерный трафик на описание одной книги (1–2 блока по 16 КБ)
DESCRIBE_DISK = 900            # примерный размер сохранённого описания, байт


class NotCached(Exception):
    pass


class TorrentFile(io.RawIOBase):
    """Файл внутри торрента как обычный файл с seek/read: недостающие куски докачиваются."""

    def __init__(self, manager: "TorrentManager", info_hash: str, entry: FileEntry, local_only: bool,
                 peek: bool = False):
        self.m, self.h, self.entry, self.local_only, self.peek = manager, info_hash, entry, local_only, peek
        self.pos = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=io.SEEK_SET):
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self.pos, io.SEEK_END: self.entry.length}[whence]
        self.pos = max(0, base + offset)
        return self.pos

    def readinto(self, b):
        n = min(len(b), self.entry.length - self.pos)
        if n <= 0:
            return 0
        if self.peek:
            data = self.m.peek_range(self.h, self.entry, self.pos, n)
        else:
            data = self.m.read_range(self.h, self.entry, self.pos, n, self.local_only)
        b[:n] = data
        self.pos += n
        return n


class TorrentManager:
    def __init__(self, lib: Library, directory: str, use_dht: bool = True,
                 extra_peers: list[tuple[str, int]] | None = None):
        self.lib = lib
        self.dir = directory
        os.makedirs(directory, exist_ok=True)
        self.store = PieceStore(os.path.join(directory, "pieces"))
        self.use_dht = use_dht
        self.extra_peers = extra_peers or []   # для тестов: заранее известные пиры
        self.sessions: dict[str, TorrentSession] = {}
        self.state: dict[str, dict] = {}
        self._files: dict[str, dict[str, FileEntry]] = {}
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._dht: DHT | None = None
        self._history: list[Metainfo] | None = None
        self._central: dict[tuple[str, str], dict[str, tuple[int, int, int]]] = {}
        self.describe_jobs: dict[int, dict] = {}
        lib.conn.execute(
            "CREATE TABLE IF NOT EXISTS torrent_history (info_hash TEXT PRIMARY KEY, name TEXT,"
            " torrent BLOB, replaced_at REAL)")
        lib.conn.commit()
        lib.torrents = self  # type: ignore[attr-defined]
        for row in self._records():
            if not lib.torrent_collections(row["info_hash"]):
                self._start_prepare(row["info_hash"])      # не доделанный импорт

    # ------------------------------------------------------------- цикл asyncio
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                threading.Thread(target=loop.run_forever, name="homelib-bt", daemon=True).start()
                self._loop = loop
                if self.use_dht:
                    self._dht = DHT()
            return self._loop

    def _run(self, coro, timeout: float):
        fut = asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())
        try:
            return fut.result(timeout + 10)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise TorrentError("время ожидания истекло") from None

    # ---------------------------------------------------------------- записи
    def _records(self) -> list[dict]:
        return self.lib._all("SELECT info_hash, name, torrent, magnet, added_at FROM torrents ORDER BY added_at")

    def _record(self, info_hash: str) -> dict | None:
        return self.lib._one("SELECT * FROM torrents WHERE info_hash = ?", (info_hash,))

    def _save_meta(self, meta: Metainfo) -> None:
        with self.lib._write_lock:
            self.lib.conn.execute("UPDATE torrents SET torrent = ?, name = ? WHERE info_hash = ?",
                                  (meta.to_torrent_bytes(), meta.name, meta.hex))
            self.lib.conn.commit()

    def session(self, info_hash: str) -> TorrentSession:
        with self._lock:
            s = self.sessions.get(info_hash)
            if s:
                return s
            rec = self._record(info_hash)
            if not rec:
                raise TorrentError("торрент не найден")
            meta = Metainfo.from_torrent_bytes(rec["torrent"]) if rec["torrent"] else None
            trackers = parse_magnet(rec["magnet"]).trackers if rec["magnet"] else []
            s = TorrentSession(bytes.fromhex(info_hash), self.store, meta, trackers, self._dht_lazy(),
                               on_meta=self._save_meta)
            s.add_peers(self.extra_peers)
            self.sessions[info_hash] = s
            return s

    def _dht_lazy(self):
        self._ensure_loop()
        return self._dht

    def meta(self, info_hash: str) -> Metainfo | None:
        return self.session(info_hash).meta

    # ------------------------------------------------------------ добавление
    def add(self, source: str) -> str:
        """Добавляет торрент (путь к .torrent, URL .torrent или magnet). Возвращает info_hash."""
        source = source.strip().strip('"')
        magnet = None
        if source.startswith("magnet:"):
            m = parse_magnet(source)
            info_hash, name, torrent, magnet = m.hex, m.name or m.hex, None, source
        else:
            if source.startswith(("http://", "https://")):
                with urllib.request.urlopen(source, timeout=60) as r:
                    data = r.read(50_000_000)
            else:
                with open(os.path.expanduser(source), "rb") as fh:
                    data = fh.read()
            meta = Metainfo.from_torrent_bytes(data)
            info_hash, name, torrent = meta.hex, meta.name, meta.to_torrent_bytes()
        with self.lib._write_lock:
            self.lib.conn.execute(
                "INSERT OR REPLACE INTO torrents(info_hash, name, torrent, magnet, added_at)"
                " VALUES (?,?,?,?,?)", (info_hash, name, torrent, magnet, time.time()))
            self.lib.conn.commit()
        with self._lock:
            old = self.sessions.pop(info_hash, None)
        if old and self._loop:
            self._loop.call_soon_threadsafe(old.stop)
        self._start_prepare(info_hash)
        return info_hash

    def _set(self, info_hash: str, **kw) -> None:
        with self._lock:
            self.state.setdefault(info_hash, {}).update(kw)

    def _start_prepare(self, info_hash: str) -> None:
        self._set(info_hash, state="queued", message="В очереди", error="", busy=True)
        threading.Thread(target=self._prepare, args=(info_hash,), daemon=True).start()

    def _prepare(self, info_hash: str) -> None:
        try:
            s = self.session(info_hash)
            meta = s.meta
            if meta is None:
                self._set(info_hash, state="metadata", message="Получение описания раздачи (magnet)…")
                meta = self._run(s.get_metadata(META_TIMEOUT), META_TIMEOUT)
                self._save_meta(meta)
            inpx_files = [f for f in meta.files if f.path.lower().endswith(".inpx") and not f.pad]
            if not inpx_files:
                raise TorrentError("в раздаче нет файла .inpx — это не библиотека в формате INPX")
            folder = os.path.join(self.dir, info_hash)
            os.makedirs(folder, exist_ok=True)
            paths = []
            for f in inpx_files:
                self._set(info_hash, state="inpx",
                          message=f"Загрузка каталога {f.name} ({f.length // 1024} КБ)…")
                data = self.read_range(info_hash, f, 0, f.length)
                path = os.path.join(folder, f.name)
                with open(path, "wb") as fh:
                    fh.write(data)
                paths.append(path)
            replace = self._previous_versions(info_hash, meta.name)
            for path in paths:
                self._set(info_hash, state="import", message=f"Импорт {os.path.basename(path)}…")

                def progress(n, _h=info_hash, _p=path):
                    self._set(_h, message=f"Импорт {os.path.basename(_p)}: {n} книг")

                same_name = [c["id"] for c in self.lib.collections()
                             if c["id"] in replace and os.path.basename(c["inpx_path"]) == os.path.basename(path)]
                self.lib.import_inpx(path, f"torrent:{info_hash}", progress, torrent_hash=info_hash,
                                     replace=same_name or replace)
                replace = [c for c in replace if c not in same_name]
            self._forget_unused()
            books = sum(c["book_count"] for c in self.lib.torrent_collections(info_hash))
            self._set(info_hash, state="ready", message=f"Готово: {books} книг", busy=False)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._set(info_hash, state="error", error=str(exc) or type(exc).__name__,
                      message="Ошибка", busy=False)

    def _previous_versions(self, info_hash: str, name: str) -> list[int]:
        """Коллекции из прежних версий той же раздачи (то же имя торрента)."""
        out = []
        for rec in self._records():
            if rec["info_hash"] != info_hash and (rec["name"] or "") == name:
                out += [c["id"] for c in self.lib.torrent_collections(rec["info_hash"])]
        return out

    def _forget_unused(self) -> None:
        """Убираем записи торрентов, у которых не осталось коллекций (старые версии)."""
        for rec in self._records():
            h = rec["info_hash"]
            busy = self.state.get(h, {}).get("busy")
            if not busy and not self.lib.torrent_collections(h):
                self._drop(h)

    def _drop(self, info_hash: str, keep_history: bool = True) -> None:
        with self.lib._write_lock:
            if keep_history:
                # Старую версию помним: её уже скачанные куски читаются для неизменившихся файлов.
                self.lib.conn.execute(
                    "INSERT OR REPLACE INTO torrent_history SELECT info_hash, name, torrent, ?"
                    " FROM torrents WHERE info_hash = ? AND torrent IS NOT NULL", (time.time(), info_hash))
            self.lib.conn.execute("DELETE FROM torrents WHERE info_hash = ?", (info_hash,))
            self.lib.conn.commit()
        self._history = None
        with self._lock:
            s = self.sessions.pop(info_hash, None)
            self.state.pop(info_hash, None)
            self._files.pop(info_hash, None)
        if s and self._loop:
            self._loop.call_soon_threadsafe(s.stop)

    def remove(self, info_hash: str) -> None:
        for c in self.lib.torrent_collections(info_hash):
            self.lib.delete_collection(c["id"])
        self._drop(info_hash, keep_history=False)

    # ---------------------------------------------------------------- статус
    def status(self) -> list[dict]:
        out = []
        for rec in self._records():
            h = rec["info_hash"]
            st = dict(self.state.get(h, {"state": "ready", "message": "", "error": ""}))
            s = self.sessions.get(h)
            st.update(info_hash=h, name=rec["name"], magnet=bool(rec["magnet"]),
                      collections=[c["name"] for c in self.lib.torrent_collections(h)])
            if s:
                st.update(s.stats())
                if s.meta:
                    st["size"] = s.meta.total_length
                    st["cached"] = len(s._haves()) * s.meta.piece_length if s._have_cache is not None else None
            if st.get("state") == "ready" and not st.get("message"):
                st["message"] = "Готово"
            out.append(st)
        return out

    # ------------------------------------------------------------------ книги
    def _file_index(self, info_hash: str) -> dict[str, FileEntry]:
        with self._lock:
            idx = self._files.get(info_hash)
            if idx is None:
                meta = self.meta(info_hash)
                if meta is None:
                    return {}
                idx = {}
                for f in meta.files:
                    if not f.pad:
                        idx.setdefault(f.name.lower(), f)
                self._files[info_hash] = idx
            return idx

    def archive(self, info_hash: str, folder: str) -> FileEntry | None:
        return self._file_index(info_hash).get(os.path.basename(folder).lower())

    def _old_versions(self) -> list[Metainfo]:
        if self._history is None:
            metas = []
            for r in self.lib._all("SELECT torrent FROM torrent_history ORDER BY replaced_at DESC LIMIT 20"):
                try:
                    metas.append(Metainfo.from_torrent_bytes(r["torrent"]))
                except Exception:  # noqa: BLE001
                    continue
            self._history = metas
        return self._history

    def _local(self, meta: Metainfo, start: int, length: int) -> bytes | None:
        """Диапазон потока торрента из кэша или None, если чего-то не хватает."""
        out = bytearray()
        for i in meta.pieces_for(start, length):
            data = self.store.get(meta.piece_hashes[i])
            if data is None:
                return None
            piece_start = i * meta.piece_length
            lo = max(start, piece_start) - piece_start
            hi = min(start + length, piece_start + len(data)) - piece_start
            out += data[lo:hi]
        return bytes(out)

    def read_range(self, info_hash: str, entry: FileEntry, offset: int, length: int,
                   local_only: bool = False) -> bytes:
        s = self.session(info_hash)
        meta = s.meta
        start = entry.offset + offset
        data = self._local(meta, start, length)
        if data is not None:
            return data
        # Тот же файл (путь и размер) в прежних версиях раздачи — уже скачанные куски.
        key = (_rel(entry.path), entry.length)
        for old in self._old_versions():
            for f in old.files:
                if not f.pad and (_rel(f.path), f.length) == key:
                    data = self._local(old, f.offset + offset, length)
                    if data is not None:
                        return data
        if local_only:
            raise NotCached()
        missing = [i for i in meta.pieces_for(start, length) if not self.store.has(meta.piece_hashes[i])]

        async def fetch_all():
            return await asyncio.gather(*(s.fetch_piece(i, FETCH_TIMEOUT) for i in missing))

        self._run(fetch_all(), FETCH_TIMEOUT)
        data = self._local(meta, start, length)
        if data is None:
            raise TorrentError("кусок пропал из кэша")
        return data

    # ------------------------------------------------------ описания книг
    def peek_range(self, info_hash: str, entry: FileEntry, offset: int, length: int) -> bytes:
        """Как read_range, но недостающее берётся блоками по 16 КБ, без загрузки кусков целиком."""
        s = self.session(info_hash)
        meta = s.meta
        start = entry.offset + offset
        try:
            return self.read_range(info_hash, entry, offset, length, local_only=True)
        except NotCached:
            pass

        async def fetch():
            parts = []
            for i in meta.pieces_for(start, length):
                piece_start = i * meta.piece_length
                lo = max(start, piece_start) - piece_start
                hi = min(start + length, piece_start + meta.piece_size(i)) - piece_start
                parts.append(s.fetch_blocks(i, lo, hi - lo, FETCH_TIMEOUT))
            return b"".join(await asyncio.gather(*parts))

        return self._run(fetch(), FETCH_TIMEOUT)

    def _central_dir(self, info_hash: str, folder: str) -> dict[str, tuple[int, int, int]]:
        """Оглавление zip-архива: имя -> (смещение заголовка, размер сжатых данных, метод)."""
        key = (info_hash, folder.lower())
        cd = self._central.get(key)
        if cd is None:
            entry = self.archive(info_hash, folder)
            if entry is None:
                raise TorrentError(f"в раздаче нет архива {folder}")
            raw = TorrentFile(self, info_hash, entry, local_only=False, peek=True)
            with zipfile.ZipFile(io.BufferedReader(raw, buffer_size=16 * 1024)) as zf:
                cd = {i.filename.lower(): (i.header_offset, i.compress_size, i.compress_type)
                      for i in zf.infolist()}
            self._central[key] = cd
        return cd

    def describe(self, info_hash: str, folder: str, inner: str) -> dict:
        """Описание книги из раздачи: ~16–32 КБ трафика вместо куска 4–16 МБ."""
        entry = self.archive(info_hash, folder)
        if entry is None:
            raise TorrentError(f"в раздаче нет архива {folder}")
        info = self._central_dir(info_hash, folder).get(inner.lower())
        if info is None:
            raise KeyError(inner)
        offset, csize, method = info
        head = self.peek_range(info_hash, entry, offset, 30)
        if head[:4] != b"PK\x03\x04":
            raise TorrentError("неверный заголовок файла в архиве")
        name_len, extra_len = struct.unpack("<HH", head[26:30])
        pos = offset + 30 + name_len + extra_len
        end = pos + csize
        out = b""
        dec = zlib.decompressobj(-15) if method == zipfile.ZIP_DEFLATED else None
        if method not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
            raise TorrentError("неподдерживаемое сжатие в архиве")
        while pos < end and b"</description>" not in out and len(out) < 1_000_000:
            n = min(16 * 1024 - (entry.offset + pos) % (16 * 1024), end - pos)   # до границы блока
            chunk = self.peek_range(info_hash, entry, pos, n)
            pos += n
            out += dec.decompress(chunk) if dec else chunk
        return fb2.description_from_head(out)

    def book_description(self, book: dict, info_hash: str) -> dict:
        """Сохранённое описание или загрузка блоками (с сохранением в базу)."""
        saved = self.lib.get_description(book)
        if saved is not None:
            return saved
        try:
            data = self.describe(info_hash, book["folder"], f"{book['file']}.{book['ext']}")
        except (ValueError, KeyError, SyntaxError, zlib.error) as exc:   # в книге нет описания / битый файл
            data = {"annotation": "", "missing": str(exc) or type(exc).__name__}
        self.lib.save_description(book, data)
        return data

    def _describe_many(self, books: list[dict], info_hash: str, cancel: threading.Event | None = None,
                       on_done=None, workers: int = 6) -> None:
        from concurrent.futures import ThreadPoolExecutor

        def one(book):
            if cancel and cancel.is_set():
                return
            try:
                self.book_description(book, info_hash)
                ok = True
            except Exception:  # noqa: BLE001 — сеть: попробуем в другой раз
                ok = False
            if on_done:
                on_done(ok)

        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(one, books))

    def prefetch(self, book_ids: list[int]) -> None:
        """Фоновая подгрузка описаний для книг, которые сейчас на экране."""
        books = []
        for bid in book_ids[:60]:
            book = self.lib.book(int(bid))
            if not book or book["ext"] != "fb2" or self.lib.get_description(book) is not None:
                continue
            coll = self.lib.collection(book["collection_id"])
            if coll and coll.get("torrent_hash"):
                books.append((book, coll["torrent_hash"]))
        with self._lock:
            pending = self.__dict__.setdefault("_prefetching", set())
            books = [(b, h) for b, h in books if b["id"] not in pending]
            pending.update(b["id"] for b, _ in books)
        if not books:
            return

        def run():
            try:
                for h in {h for _, h in books}:
                    self._describe_many([b for b, hh in books if hh == h], h, workers=4)
            finally:
                with self._lock:
                    pending.difference_update(b["id"] for b, _ in books)

        threading.Thread(target=run, daemon=True).start()

    def describe_all(self, coll_id: int) -> None:
        """Скачать описания всех книг коллекции (в фоне, можно остановить)."""
        coll = self.lib.collection(coll_id)
        if not coll or not coll.get("torrent_hash"):
            raise ValueError("это не торрент-коллекция")
        with self._lock:
            job = self.describe_jobs.get(coll_id)
            if job and job["running"]:
                return
            s = self.session(coll["torrent_hash"])
            job = {"running": True, "cancel": threading.Event(), "ok": 0, "failed": 0,
                   "started": time.time(), "traffic0": s.bytes_down, "error": ""}
            self.describe_jobs[coll_id] = job

        def done(ok):
            with self._lock:
                job["ok" if ok else "failed"] += 1

        def run():
            try:
                while not job["cancel"].is_set():
                    batch = self.lib.books_without_description(coll_id, 300)
                    if not batch:
                        break
                    failed_before = job["failed"]
                    self._describe_many(batch, coll["torrent_hash"], job["cancel"], done)
                    if job["failed"] - failed_before == len(batch):
                        job["error"] = "раздающие не отвечают — попробуйте позже"
                        break
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc()
                job["error"] = str(exc)
            finally:
                job["running"] = False

        threading.Thread(target=run, daemon=True).start()

    def describe_stop(self, coll_id: int) -> None:
        job = self.describe_jobs.get(coll_id)
        if job:
            job["cancel"].set()

    def describe_status(self, coll_id: int) -> dict:
        st = self.lib.description_stats(coll_id)
        coll = self.lib.collection(coll_id)
        job = self.describe_jobs.get(coll_id)
        st["running"] = bool(job and job["running"])
        st["error"] = job["error"] if job else ""
        remaining = st["total"] - st["done"]
        st["estimate_traffic"] = remaining * DESCRIBE_TRAFFIC
        st["estimate_disk"] = remaining * (st["bytes"] // st["done"] if st["done"] else DESCRIBE_DISK)
        if job and coll and coll.get("torrent_hash") in self.sessions:
            s = self.sessions[coll["torrent_hash"]]
            st["traffic"] = s.bytes_down - job["traffic0"]
            elapsed = max(1.0, time.time() - job["started"])
            st["per_second"] = job["ok"] / elapsed
        return st

    def open_zip(self, info_hash: str, folder: str, local_only: bool = False) -> zipfile.ZipFile:
        entry = self.archive(info_hash, folder)
        if entry is None:
            raise TorrentError(f"в раздаче нет архива {folder}")
        raw = TorrentFile(self, info_hash, entry, local_only)
        return zipfile.ZipFile(io.BufferedReader(raw, buffer_size=64 * 1024))

    def read_book(self, info_hash: str, folder: str, inner: str) -> bytes:
        with self.open_zip(info_hash, folder) as zf:
            return zf.read(_zip_name(zf, inner))

    def is_cached(self, info_hash: str, folder: str, inner: str) -> bool:
        """Книга уже скачана (откроется без сети)?"""
        try:
            entry = self.archive(info_hash, folder)
            if entry is None:
                return False
            with self.open_zip(info_hash, folder, local_only=True) as zf:
                info = zf.getinfo(_zip_name(zf, inner))
            size = 30 + len(info.orig_filename.encode()) + len(info.extra) + 1024 + info.compress_size
            length = min(size, entry.length - info.header_offset)
            self.read_range(info_hash, entry, info.header_offset, length, local_only=True)
            return True
        except (NotCached, KeyError, zipfile.BadZipFile, TorrentError):
            return False


def _rel(path: str) -> str:
    """Путь файла без корневой папки торрента (она может называться по-новому)."""
    return path.split("/", 1)[-1].lower()


def _zip_name(zf: zipfile.ZipFile, inner: str) -> str:
    try:
        zf.getinfo(inner)
        return inner
    except KeyError:
        for name in zf.namelist():
            if name.lower() == inner.lower():
                return name
    raise KeyError(inner)
