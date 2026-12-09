"""Хранилище библиотеки на SQLite: импорт INPX и запросы для интерфейса."""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from typing import Any, Callable

from .genres import GENRES, genre_info
from .inpx import InpxFile

SCHEMA = """
CREATE TABLE IF NOT EXISTS collections (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    inpx_path   TEXT NOT NULL,
    lib_dir     TEXT NOT NULL,
    description TEXT DEFAULT '',
    version     TEXT DEFAULT '',
    imported_at REAL,
    book_count  INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS authors (
    id            INTEGER PRIMARY KEY,
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    last          TEXT, first TEXT, middle TEXT,
    name          TEXT NOT NULL,
    sort_key      TEXT NOT NULL,
    book_count    INTEGER DEFAULT 0,
    UNIQUE (collection_id, name)
);
CREATE INDEX IF NOT EXISTS ix_authors_sort ON authors(collection_id, sort_key);
CREATE TABLE IF NOT EXISTS series (
    id            INTEGER PRIMARY KEY,
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    name          TEXT NOT NULL,
    sort_key      TEXT NOT NULL,
    book_count    INTEGER DEFAULT 0,
    UNIQUE (collection_id, name)
);
CREATE INDEX IF NOT EXISTS ix_series_sort ON series(collection_id, sort_key);
CREATE TABLE IF NOT EXISTS books (
    id            INTEGER PRIMARY KEY,
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    title         TEXT NOT NULL,
    sort_key      TEXT NOT NULL,
    series_id     INTEGER REFERENCES series(id),
    serno         INTEGER DEFAULT 0,
    file          TEXT NOT NULL,
    ext           TEXT NOT NULL,
    folder        TEXT NOT NULL,
    size          INTEGER DEFAULT 0,
    libid         TEXT,
    deleted       INTEGER DEFAULT 0,
    date          TEXT,
    lang          TEXT,
    rating        INTEGER DEFAULT 0,
    keywords      TEXT,
    authors_text  TEXT,
    genres_text   TEXT
);
CREATE INDEX IF NOT EXISTS ix_books_coll ON books(collection_id, sort_key);
CREATE INDEX IF NOT EXISTS ix_books_series ON books(series_id, serno);
CREATE INDEX IF NOT EXISTS ix_books_date ON books(collection_id, date);
CREATE TABLE IF NOT EXISTS book_authors (
    book_id   INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    author_id INTEGER NOT NULL REFERENCES authors(id) ON DELETE CASCADE,
    PRIMARY KEY (author_id, book_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_ba_book ON book_authors(book_id);
CREATE TABLE IF NOT EXISTS book_genres (
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    code    TEXT NOT NULL,
    PRIMARY KEY (code, book_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_bg_book ON book_genres(book_id);
CREATE TABLE IF NOT EXISTS favorites (
    book_id  INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    added_at REAL
);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS books_fts USING fts5(
    title, authors, series, keywords,
    tokenize = "unicode61 remove_diacritics 2"
);
"""

BOOK_COLUMNS = """
    b.id, b.collection_id, b.title, b.serno, b.file, b.ext, b.folder, b.size,
    b.libid, b.deleted, b.date, b.lang, b.rating, b.keywords, b.is_new,
    b.authors_text AS authors, b.genres_text AS genres,
    s.id AS series_id, s.name AS series,
    (SELECT 1 FROM favorites f WHERE f.book_id = b.id) AS favorite
"""


def norm(text: str) -> str:
    """Ключ для сортировки/поиска: регистр и «ё» не важны."""
    return (text or "").casefold().replace("ё", "е").strip()


def _first_letter(sort_key: str) -> str:
    ch = sort_key[:1]
    if ("a" <= ch <= "z") or ("а" <= ch <= "я"):
        return ch.upper()
    return "#"


class Library:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._local = threading.local()
        self._write_lock = threading.Lock()
        conn = self.conn
        conn.executescript(SCHEMA)
        # Миграции старых баз: пометка «новинка» у книг и время появления новинок.
        if "is_new" not in {r["name"] for r in conn.execute("PRAGMA table_info(books)")}:
            conn.execute("ALTER TABLE books ADD COLUMN is_new INTEGER DEFAULT 0")
        if "news_at" not in {r["name"] for r in conn.execute("PRAGMA table_info(collections)")}:
            conn.execute("ALTER TABLE collections ADD COLUMN news_at REAL")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_books_new ON books(collection_id, is_new)")
        try:
            conn.executescript(FTS_SCHEMA)
            self.has_fts = True
        except sqlite3.OperationalError:
            self.has_fts = False
        conn.commit()

    # ------------------------------------------------------------------ util
    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=60)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.create_function("norm", 1, norm, deterministic=True)
            self._local.conn = conn
        return conn

    def _all(self, sql: str, params: Any = ()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: Any = ()) -> dict | None:
        row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    # ---------------------------------------------------------------- import
    def import_inpx(
        self,
        inpx_path: str,
        lib_dir: str | None = None,
        progress: Callable[[int], None] | None = None,
        replace: list[int] | None = None,
    ) -> int:
        """Импортирует INPX. Повторный импорт того же файла заменяет коллекцию
        (как и коллекции из replace). Избранное переносится в новую версию.

        Новинки: книги, которых не было в прежней версии коллекции (сравнение по архиву и
        имени файла), помечаются is_new; непросмотренные новинки прежней версии сохраняются.
        При первом импорте новинок нет. Возвращает id коллекции.
        """
        inpx_path = os.path.abspath(inpx_path)
        lib_dir = os.path.abspath(lib_dir or os.path.dirname(inpx_path))
        with self._write_lock, InpxFile(inpx_path) as inpx:
            conn = self.conn
            old_ids = {r["id"] for r in conn.execute(
                "SELECT id FROM collections WHERE inpx_path = ?", (inpx_path,))}
            old_ids |= set(replace or [])
            kept_favorites: list[tuple] = []
            old_keys: set[str] = set()       # «архив/файл» книг прежней версии
            old_new: set[str] = set()        # из них — ещё не просмотренные новинки
            old_news_at = None
            for old_id in old_ids:
                for r in conn.execute("SELECT folder, file, is_new FROM books WHERE collection_id = ?",
                                      (old_id,)):
                    key = f"{r['folder']}/{r['file']}"
                    old_keys.add(key)
                    if r["is_new"]:
                        old_new.add(key)
                row = conn.execute("SELECT news_at FROM collections WHERE id = ?", (old_id,)).fetchone()
                if row and row["news_at"]:
                    old_news_at = max(old_news_at or 0, row["news_at"])
                kept_favorites += [tuple(r) for r in conn.execute(
                    "SELECT b.folder, b.file, f.added_at FROM favorites f JOIN books b ON b.id = f.book_id"
                    " WHERE b.collection_id = ?", (old_id,))]
                self._delete_collection(old_id)
            info = inpx.info
            cur = conn.execute(
                "INSERT INTO collections(name, inpx_path, lib_dir, description, version, imported_at)"
                " VALUES (?,?,?,?,?,?)",
                (info.name, inpx_path, lib_dir, info.description, info.version, time.time()),
            )
            coll_id = cur.lastrowid
            author_ids: dict[str, int] = {}
            series_ids: dict[str, int] = {}
            count = 0
            new_count = 0
            first_import = not old_keys
            book_authors: list[tuple[int, int]] = []
            book_genres: list[tuple[int, str]] = []
            fts_rows: list[tuple] = []

            def flush():
                conn.executemany("INSERT OR IGNORE INTO book_authors VALUES (?,?)", book_authors)
                conn.executemany("INSERT OR IGNORE INTO book_genres VALUES (?,?)", book_genres)
                if self.has_fts and fts_rows:
                    conn.executemany(
                        "INSERT INTO books_fts(rowid, title, authors, series, keywords) VALUES (?,?,?,?,?)",
                        fts_rows,
                    )
                book_authors.clear()
                book_genres.clear()
                fts_rows.clear()

            for rec in inpx.records():
                a_ids = []
                for a in rec.authors:
                    key = a.full_name
                    aid = author_ids.get(key)
                    if aid is None:
                        aid = conn.execute(
                            "INSERT INTO authors(collection_id,last,first,middle,name,sort_key)"
                            " VALUES (?,?,?,?,?,?)",
                            (coll_id, a.last, a.first, a.middle, key, norm(key)),
                        ).lastrowid
                        author_ids[key] = aid
                    a_ids.append(aid)
                sid = None
                if rec.series:
                    sid = series_ids.get(rec.series)
                    if sid is None:
                        sid = conn.execute(
                            "INSERT INTO series(collection_id,name,sort_key) VALUES (?,?,?)",
                            (coll_id, rec.series, norm(rec.series)),
                        ).lastrowid
                        series_ids[rec.series] = sid
                authors_text = ", ".join(a.full_name for a in rec.authors)
                key = f"{rec.folder}/{rec.file}"
                is_new = 0 if first_import or rec.deleted else int(key not in old_keys or key in old_new)
                new_count += is_new
                bid = conn.execute(
                    "INSERT INTO books(collection_id,title,sort_key,series_id,serno,file,ext,folder,size,"
                    "libid,deleted,date,lang,rating,keywords,authors_text,genres_text,is_new)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (coll_id, rec.title, norm(rec.title), sid, rec.serno, rec.file, rec.ext,
                     rec.folder, rec.size, rec.libid, int(rec.deleted), rec.date, rec.lang,
                     rec.rating, rec.keywords, authors_text, ":".join(rec.genres), is_new),
                ).lastrowid
                book_authors.extend((bid, aid) for aid in a_ids)
                book_genres.extend((bid, g) for g in rec.genres)
                fts_rows.append((bid, norm(rec.title), norm(authors_text), norm(rec.series), norm(rec.keywords)))
                count += 1
                if count % 5000 == 0:
                    flush()
                    if progress:
                        progress(count)
            flush()
            conn.execute(
                "UPDATE authors SET book_count = (SELECT count(*) FROM book_authors ba"
                " JOIN books b ON b.id = ba.book_id WHERE ba.author_id = authors.id AND b.deleted = 0)"
                " WHERE collection_id = ?", (coll_id,))
            conn.execute(
                "UPDATE series SET book_count = (SELECT count(*) FROM books b"
                " WHERE b.series_id = series.id AND b.deleted = 0) WHERE collection_id = ?", (coll_id,))
            # Время появления новинок: прежнее, если добавились только старые непросмотренные.
            fresh = new_count > len(old_new)
            news_at = (time.time() if fresh else old_news_at) if new_count else None
            conn.execute("UPDATE collections SET book_count = ?, news_at = ? WHERE id = ?",
                         (count, news_at, coll_id))
            for folder, file, added_at in kept_favorites:
                conn.execute(
                    "INSERT OR IGNORE INTO favorites SELECT id, ? FROM books"
                    " WHERE collection_id = ? AND folder = ? AND file = ?",
                    (added_at, coll_id, folder, file))
            conn.commit()
            if progress:
                progress(count)
            return coll_id

    def _delete_collection(self, coll_id: int) -> None:
        conn = self.conn
        if self.has_fts:
            conn.execute(
                "DELETE FROM books_fts WHERE rowid IN (SELECT id FROM books WHERE collection_id = ?)",
                (coll_id,))
        conn.execute("DELETE FROM books WHERE collection_id = ?", (coll_id,))
        conn.execute("DELETE FROM authors WHERE collection_id = ?", (coll_id,))
        conn.execute("DELETE FROM series WHERE collection_id = ?", (coll_id,))
        conn.execute("DELETE FROM collections WHERE id = ?", (coll_id,))

    def delete_collection(self, coll_id: int) -> None:
        with self._write_lock:
            self._delete_collection(coll_id)
            self.conn.commit()

    # --------------------------------------------------------------- queries
    def collections(self) -> list[dict]:
        return self._all("SELECT * FROM collections ORDER BY name")

    def collection(self, coll_id: int) -> dict | None:
        return self._one("SELECT * FROM collections WHERE id = ?", (coll_id,))

    def letters(self, coll_id: int, kind: str) -> list[dict]:
        table = "authors" if kind == "authors" else "series"
        counts: dict[str, int] = {}
        for row in self.conn.execute(
            f"SELECT substr(sort_key, 1, 3) AS k, count(*) AS n FROM {table}"
            f" WHERE collection_id = ? AND book_count > 0 GROUP BY k", (coll_id,)
        ):
            letter = _first_letter(row["k"])
            counts[letter] = counts.get(letter, 0) + row["n"]

        def order(letter: str):
            if letter == "#":
                return (2, letter)
            return (0 if "А" <= letter <= "Я" else 1, letter)

        return [{"letter": l, "count": counts[l]} for l in sorted(counts, key=order)]

    def _named_list(self, table: str, coll_id: int, letter: str, query: str,
                    limit: int, offset: int) -> dict:
        where = ["collection_id = ?", "book_count > 0"]
        params: list[Any] = [coll_id]
        if query:
            where.append("sort_key LIKE ? ESCAPE '\\'")
            params.append("%" + _like_escape(norm(query)) + "%")
        elif letter and letter != "#":
            lo = norm(letter)
            where.append("sort_key >= ? AND sort_key < ?")
            params += [lo, lo[:-1] + chr(ord(lo[-1]) + 1)]
        elif letter == "#":
            where.append("NOT (substr(sort_key,1,1) BETWEEN 'a' AND 'z'"
                         " OR substr(sort_key,1,1) BETWEEN 'а' AND 'я')")
        cond = " AND ".join(where)
        total = self.conn.execute(f"SELECT count(*) FROM {table} WHERE {cond}", params).fetchone()[0]
        items = self._all(
            f"SELECT id, name, book_count FROM {table} WHERE {cond} ORDER BY sort_key LIMIT ? OFFSET ?",
            params + [limit, offset])
        return {"total": total, "items": items}

    def authors(self, coll_id, letter="", query="", limit=200, offset=0) -> dict:
        return self._named_list("authors", coll_id, letter, query, limit, offset)

    def series(self, coll_id, letter="", query="", limit=200, offset=0) -> dict:
        return self._named_list("series", coll_id, letter, query, limit, offset)

    def genres(self, coll_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT bg.code, count(*) AS n FROM book_genres bg JOIN books b ON b.id = bg.book_id"
            " WHERE b.collection_id = ? AND b.deleted = 0 GROUP BY bg.code", (coll_id,)).fetchall()
        groups: dict[str, list[dict]] = {}
        for row in rows:
            group, name = genre_info(row["code"])
            groups.setdefault(group, []).append({"code": row["code"], "name": name, "count": row["n"]})
        order = list(dict.fromkeys(g for g, _ in GENRES.values()))
        result = []
        for group in sorted(groups, key=lambda g: order.index(g) if g in order else len(order)):
            items = sorted(groups[group], key=lambda x: x["name"])
            result.append({"group": group, "count": sum(i["count"] for i in items), "genres": items})
        return result

    def languages(self, coll_id: int) -> list[dict]:
        return self._all(
            "SELECT lang, count(*) AS count FROM books WHERE collection_id = ? AND deleted = 0"
            " GROUP BY lang ORDER BY count DESC", (coll_id,))

    # --------------------------------------------------------------- новинки
    def news(self, coll_id: int) -> dict:
        """Сводка новинок коллекции: количество, когда появились, жанры."""
        row = self.conn.execute(
            "SELECT count(*) AS n FROM books WHERE collection_id = ? AND is_new = 1 AND deleted = 0",
            (coll_id,)).fetchone()
        coll = self.collection(coll_id) or {}
        result = {"count": row["n"], "since": coll.get("news_at"), "genres": []}
        if row["n"]:
            rows = self.conn.execute(
                "SELECT bg.code, count(*) AS n FROM book_genres bg JOIN books b ON b.id = bg.book_id"
                " WHERE b.collection_id = ? AND b.is_new = 1 AND b.deleted = 0 GROUP BY bg.code"
                " ORDER BY n DESC", (coll_id,)).fetchall()
            result["genres"] = [{"code": r["code"], "name": genre_info(r["code"])[1], "count": r["n"]}
                                for r in rows]
        return result

    def dismiss_news(self, coll_id: int) -> None:
        """Закрыть раздел новинок: снять пометку со всех книг коллекции."""
        with self._write_lock:
            self.conn.execute("UPDATE books SET is_new = 0 WHERE collection_id = ? AND is_new = 1", (coll_id,))
            self.conn.execute("UPDATE collections SET news_at = NULL WHERE id = ?", (coll_id,))
            self.conn.commit()

    def books(self, coll_id: int, *, author: int | None = None, series: int | None = None,
              genre: str | None = None, query: str = "", title: str = "", author_name: str = "",
              favorites: bool = False, new: bool = False, lang: str = "", show_deleted: bool = False,
              sort: str = "", limit: int = 500, offset: int = 0) -> dict:
        joins = ["LEFT JOIN series s ON s.id = b.series_id"]
        where = ["b.collection_id = ?"]
        params: list[Any] = [coll_id]
        default_sort = "b.sort_key"
        if author:
            joins.append("JOIN book_authors ba ON ba.book_id = b.id AND ba.author_id = ?")
            params.insert(0, author)
            default_sort = "s.sort_key IS NULL, s.sort_key, b.serno, b.sort_key"
        if series:
            where.append("b.series_id = ?")
            params.append(series)
            default_sort = "b.serno, b.sort_key"
        if genre:
            where.append("b.id IN (SELECT book_id FROM book_genres WHERE code = ?)")
            params.append(genre)
        if favorites:
            where.append("b.id IN (SELECT book_id FROM favorites)")
        if new:
            where.append("b.is_new = 1")
            if not (author or series):
                default_sort = "norm(b.authors_text), b.sort_key"
        if lang:
            where.append("b.lang = ?")
            params.append(lang)
        if not show_deleted:
            where.append("b.deleted = 0")
        if query:
            if self.has_fts and _fts_query(query):
                where.append("b.id IN (SELECT rowid FROM books_fts WHERE books_fts MATCH ?)")
                params.append(_fts_query(query))
            else:
                for word in norm(query).split():
                    where.append("(norm(b.title) LIKE ? ESCAPE '\\' OR norm(b.authors_text) LIKE ?"
                                 " ESCAPE '\\' OR norm(coalesce(s.name,'')) LIKE ? ESCAPE '\\')")
                    pat = "%" + _like_escape(word) + "%"
                    params += [pat, pat, pat]
        if title:
            where.append("b.sort_key LIKE ? ESCAPE '\\'")
            params.append("%" + _like_escape(norm(title)) + "%")
        if author_name:
            where.append("norm(b.authors_text) LIKE ? ESCAPE '\\'")
            params.append("%" + _like_escape(norm(author_name)) + "%")
        order = {
            "title": "b.sort_key",
            "date": "b.date DESC, b.id DESC",
            "size": "b.size DESC",
            "rating": "b.rating DESC, b.sort_key",
            "authors": "norm(b.authors_text), b.sort_key",
        }.get(sort, default_sort)
        base = f"FROM books b {' '.join(joins)} WHERE {' AND '.join(where)}"
        total = self.conn.execute(f"SELECT count(*) {base}", params).fetchone()[0]
        items = self._all(
            f"SELECT {BOOK_COLUMNS} {base} ORDER BY {order} LIMIT ? OFFSET ?",
            params + [limit, offset])
        for item in items:
            _decorate(item)
        return {"total": total, "items": items}

    def book(self, book_id: int) -> dict | None:
        item = self._one(
            f"SELECT {BOOK_COLUMNS} FROM books b LEFT JOIN series s ON s.id = b.series_id"
            " WHERE b.id = ?", (book_id,))
        if not item:
            return None
        _decorate(item)
        item["author_list"] = self._all(
            "SELECT a.id, a.name FROM book_authors ba JOIN authors a ON a.id = ba.author_id"
            " WHERE ba.book_id = ? ORDER BY a.sort_key", (book_id,))
        return item

    def set_favorite(self, book_id: int, value: bool) -> None:
        with self._write_lock:
            if value:
                self.conn.execute("INSERT OR REPLACE INTO favorites VALUES (?, ?)", (book_id, time.time()))
            else:
                self.conn.execute("DELETE FROM favorites WHERE book_id = ?", (book_id,))
            self.conn.commit()

    def book_path(self, book: dict) -> tuple[str, str]:
        """(путь к zip-архиву, имя файла внутри архива)."""
        coll = self.collection(book["collection_id"])
        archive = os.path.join(coll["lib_dir"], book["folder"])
        return archive, f"{book['file']}.{book['ext']}"


def _decorate(item: dict) -> None:
    codes = [c for c in (item.get("genres") or "").split(":") if c]
    item["genre_list"] = [{"code": c, "name": genre_info(c)[1]} for c in codes]
    item["favorite"] = bool(item.get("favorite"))
    item["deleted"] = bool(item.get("deleted"))
    item["is_new"] = bool(item.get("is_new"))


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_query(text: str) -> str:
    words = re.findall(r"\w+", norm(text), flags=re.UNICODE)
    return " ".join(f'"{w}"*' for w in words)
