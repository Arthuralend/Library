"""OPDS-каталог (Atom) для читалок: FBReader, KOReader, PocketBook, Moon+ и др."""
from __future__ import annotations

import time
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape

from .db import Library

NAV = "application/atom+xml;profile=opds-catalog;kind=navigation"
ACQ = "application/atom+xml;profile=opds-catalog;kind=acquisition"
PAGE = 50

MIME = {
    "fb2": "application/fb2+xml", "epub": "application/epub+zip", "pdf": "application/pdf",
    "djvu": "image/vnd.djvu", "mobi": "application/x-mobipocket-ebook", "txt": "text/plain",
    "rtf": "application/rtf", "doc": "application/msword", "html": "text/html",
}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _feed(feed_id: str, title: str, entries: list[str], self_href: str, kind: str,
          extra_links: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/"'
        ' xmlns:opds="http://opds-spec.org/2010/catalog"'
        ' xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">\n'
        f"<id>{escape(feed_id)}</id><title>{escape(title)}</title><updated>{_now()}</updated>\n"
        f'<link rel="self" href="{escape(self_href)}" type="{kind}"/>\n'
        f'<link rel="start" href="/opds" type="{NAV}"/>\n'
        f'<link rel="search" href="/opds/opensearch.xml" type="application/opensearchdescription+xml"/>\n'
        f"{extra_links}" + "\n".join(entries) + "\n</feed>\n"
    )


def _nav_entry(entry_id: str, title: str, href: str, content: str = "", kind: str = NAV) -> str:
    return (
        f"<entry><id>{escape(entry_id)}</id><title>{escape(title)}</title><updated>{_now()}</updated>"
        f'<content type="text">{escape(content)}</content>'
        f'<link rel="subsection" href="{escape(href)}" type="{kind}"/></entry>'
    )


def _book_entry(book: dict) -> str:
    bid = book["id"]
    authors = "".join(
        f"<author><name>{escape(a.strip())}</name></author>"
        for a in (book.get("authors") or "").split(",") if a.strip())
    info = []
    if book.get("series"):
        info.append(f"Серия: {book['series']}" + (f" #{book['serno']}" if book.get("serno") else ""))
    if book.get("genre_list"):
        info.append("Жанр: " + ", ".join(g["name"] for g in book["genre_list"]))
    if book.get("lang"):
        info.append(f"Язык: {book['lang']}")
    if book.get("size"):
        info.append(f"Размер: {book['size'] // 1024} КБ")
    ext = book["ext"]
    mime = MIME.get(ext, "application/octet-stream")
    cats = "".join(
        f'<category term="{escape(g["code"])}" label="{escape(g["name"])}"/>'
        for g in book.get("genre_list", []))
    links = (
        f'<link rel="http://opds-spec.org/acquisition/open-access" href="/api/books/{bid}/download?fmt=zip"'
        f' type="{mime}+zip"/>'
        f'<link rel="http://opds-spec.org/acquisition/open-access" href="/api/books/{bid}/download"'
        f' type="{mime}"/>'
    )
    if ext == "fb2":
        links = (f'<link rel="http://opds-spec.org/acquisition/open-access" href="/api/books/{bid}/download?fmt=epub"'
                 ' type="application/epub+zip"/>') + links
        links += (f'<link rel="http://opds-spec.org/image" href="/api/books/{bid}/cover" type="image/jpeg"/>'
                  f'<link rel="http://opds-spec.org/image/thumbnail" href="/api/books/{bid}/cover"'
                  ' type="image/jpeg"/>')
    return (
        f"<entry><id>urn:homelib:book:{bid}</id><title>{escape(book['title'])}</title>"
        f"<updated>{_now()}</updated>{authors}{cats}"
        f"<dc:language>{escape(book.get('lang') or '')}</dc:language>"
        f'<content type="text">{escape(". ".join(info))}</content>{links}</entry>'
    )


def _paging(path: str, params: dict, offset: int, total: int, kind: str) -> str:
    links = ""
    if offset + PAGE < total:
        q = dict(params, offset=offset + PAGE)
        links += f'<link rel="next" href="{escape(path + "?" + urlencode(q))}" type="{kind}"/>\n'
    if offset > 0:
        q = dict(params, offset=max(0, offset - PAGE))
        links += f'<link rel="previous" href="{escape(path + "?" + urlencode(q))}" type="{kind}"/>\n'
    return links


def opensearch() -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">'
        "<ShortName>HomeLib</ShortName><Description>Поиск книг</Description>"
        "<InputEncoding>UTF-8</InputEncoding><OutputEncoding>UTF-8</OutputEncoding>"
        f'<Url type="{ACQ}" template="/opds/search?q={{searchTerms}}"/>'
        "</OpenSearchDescription>"
    )


def handle(lib: Library, path: str, query: dict[str, str]) -> str | None:
    """Возвращает XML или None (404)."""
    parts = [p for p in path.split("/") if p][1:]  # без "opds"
    offset = int(query.get("offset", 0) or 0)
    collections = lib.collections()
    if not collections:
        return _feed("urn:homelib:root", "Библиотека пуста", [], "/opds", NAV)

    if not parts:
        if len(collections) == 1:
            parts = ["c", str(collections[0]["id"])]
        else:
            entries = [_nav_entry(f"urn:homelib:c:{c['id']}", c["name"], f"/opds/c/{c['id']}",
                                  f"Книг: {c['book_count']}") for c in collections]
            return _feed("urn:homelib:root", "Коллекции", entries, "/opds", NAV)

    if parts[0] == "search":
        q = query.get("q", "").strip()
        coll = int(query.get("c") or collections[0]["id"])
        res = lib.books(coll, query=q, limit=PAGE, offset=offset, sort="title")
        entries = [_book_entry(b) for b in res["items"]]
        return _feed(f"urn:homelib:search:{q}", f"Поиск: {q}", entries, f"/opds/search?q={quote(q)}",
                     ACQ, _paging("/opds/search", {"q": q, "c": coll}, offset, res["total"], ACQ))

    if parts[0] != "c" or len(parts) < 2 or not parts[1].isdigit():
        return None
    coll_id = int(parts[1])
    coll = lib.collection(coll_id)
    if not coll:
        return None
    base = f"/opds/c/{coll_id}"
    rest = parts[2:]

    if not rest:
        entries = [
            _nav_entry(f"{base}/authors", "Авторы", f"{base}/authors", "Каталог по авторам"),
            _nav_entry(f"{base}/series", "Серии", f"{base}/series", "Каталог по сериям"),
            _nav_entry(f"{base}/genres", "Жанры", f"{base}/genres", "Каталог по жанрам"),
            _nav_entry(f"{base}/new", "Новые поступления", f"{base}/new", "Последние добавленные книги",
                       ACQ),
        ]
        return _feed(f"urn:homelib:c:{coll_id}", coll["name"], entries, base, NAV)

    section = rest[0]
    if section in ("authors", "series"):
        if len(rest) > 1 and rest[1].isdigit():
            item_id = int(rest[1])
            kw = {"author": item_id} if section == "authors" else {"series": item_id}
            res = lib.books(coll_id, limit=PAGE, offset=offset, **kw)
            entries = [_book_entry(b) for b in res["items"]]
            path = f"{base}/{section}/{item_id}"
            return _feed(f"urn:homelib:{path}", "Книги", entries, path, ACQ,
                         _paging(path, {}, offset, res["total"], ACQ))
        letter = query.get("letter", "")
        if not letter:
            entries = [
                _nav_entry(f"{base}/{section}/{l['letter']}", l["letter"],
                           f"{base}/{section}?{urlencode({'letter': l['letter']})}", f"{l['count']}")
                for l in lib.letters(coll_id, section)]
            return _feed(f"urn:homelib:{base}/{section}", "Авторы" if section == "authors" else "Серии",
                         entries, f"{base}/{section}", NAV)
        getter = lib.authors if section == "authors" else lib.series
        res = getter(coll_id, letter=letter, limit=PAGE, offset=offset)
        entries = [_nav_entry(f"urn:homelib:{section}:{i['id']}", i["name"], f"{base}/{section}/{i['id']}",
                              f"Книг: {i['book_count']}", ACQ) for i in res["items"]]
        path = f"{base}/{section}"
        return _feed(f"urn:homelib:{path}:{letter}", letter, entries, f"{path}?letter={quote(letter)}", NAV,
                     _paging(path, {"letter": letter}, offset, res["total"], NAV))

    if section == "genres":
        tree = lib.genres(coll_id)
        if len(rest) == 1:
            entries = [_nav_entry(f"{base}/genres/g{i}", g["group"], f"{base}/genres/g{i}",
                                  f"Книг: {g['count']}") for i, g in enumerate(tree)]
            return _feed(f"urn:homelib:{base}/genres", "Жанры", entries, f"{base}/genres", NAV)
        key = rest[1]
        if key.startswith("g") and key[1:].isdigit() and int(key[1:]) < len(tree):
            group = tree[int(key[1:])]
            entries = [_nav_entry(f"{base}/genres/{g['code']}", g["name"], f"{base}/genres/{g['code']}",
                                  f"Книг: {g['count']}", ACQ) for g in group["genres"]]
            return _feed(f"urn:homelib:{base}/genres/{key}", group["group"], entries,
                         f"{base}/genres/{key}", NAV)
        res = lib.books(coll_id, genre=key, limit=PAGE, offset=offset, sort="title")
        entries = [_book_entry(b) for b in res["items"]]
        path = f"{base}/genres/{key}"
        return _feed(f"urn:homelib:{path}", key, entries, path, ACQ,
                     _paging(path, {}, offset, res["total"], ACQ))

    if section == "new":
        res = lib.books(coll_id, limit=PAGE, offset=offset, sort="date")
        entries = [_book_entry(b) for b in res["items"]]
        return _feed(f"urn:homelib:{base}/new", "Новые поступления", entries, f"{base}/new", ACQ,
                     _paging(f"{base}/new", {}, offset, min(res["total"], 500), ACQ))
    return None
