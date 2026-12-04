"""Конвертация FB2 → EPUB 3 (с оглавлением NCX для старых читалок).

Что переносится: обложка, титульная страница с аннотацией, главы (по разделам FB2, части
с подглавами делятся дальше), иллюстрации, стихи, эпиграфы, таблицы, сноски (всплывающие
в Apple Books, Kobo и др.), серия и номер (в формате EPUB 3 и calibre), жанры, переводчики,
издательство, ISBN.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import re
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field

from . import fb2
from .genres import genre_info

XHTML_NS = "http://www.w3.org/1999/xhtml"
EPUB_NS = "http://www.idpf.org/2007/ops"
SPLIT_DEPTH = 2          # части → главы: делим не глубже двух уровней разделов
BIG_SECTION = 300_000    # раздел больше этого (символов) делим на подразделы

CSS = """\
body { font-family: serif; line-height: 1.45; margin: 0 4%; }
p { margin: 0; text-indent: 1.5em; text-align: justify; }
h1, h2, h3, h4, h5, h6 { text-align: center; text-indent: 0; margin: 1.4em 0 .8em; page-break-after: avoid; }
h1 { font-size: 1.6em; } h2 { font-size: 1.35em; } h3 { font-size: 1.2em; } h4, h5, h6 { font-size: 1.05em; }
.subtitle { text-align: center; text-indent: 0; font-weight: bold; margin: 1em 0; }
.empty-line { margin: 0; height: 1em; }
blockquote { margin: 1em 0 1em 25%; font-style: italic; }
blockquote p { text-indent: 0; }
.text-author { text-align: right; font-weight: bold; font-style: italic; text-indent: 0; }
.poem { margin: 1em 0 1em 2em; }
.stanza { margin: 0 0 .8em; }
.v { text-indent: 0; text-align: left; }
.image { text-align: center; text-indent: 0; margin: 1em 0; }
img { max-width: 100%; }
table { border-collapse: collapse; margin: 1em auto; }
td, th { border: 1px solid #999; padding: .2em .4em; }
a.noteref { font-size: .75em; vertical-align: super; line-height: 0; text-decoration: none; }
aside.footnote { margin: 0 0 1em; font-size: .9em; }
aside.footnote p { text-indent: 0; }
.titlepage { text-align: center; margin-top: 15%; }
.titlepage p { text-indent: 0; text-align: center; }
.titlepage .annotation p { text-indent: 1.5em; text-align: justify; }
.titlepage .authors { font-size: 1.2em; margin-bottom: 1em; }
.titlepage .series { font-style: italic; margin: .5em 0; }
.titlepage .info { font-size: .85em; margin-top: 2em; }
.titlepage .annotation { text-align: justify; margin-top: 2em; }
.cover { text-align: center; margin: 0; padding: 0; }
.cover img { height: 98%; max-width: 100%; }
"""

MEDIA = {"jpeg": ("image/jpeg", "jpg"), "png": ("image/png", "png"), "gif": ("image/gif", "gif"),
         "svg": ("image/svg+xml", "svg"), "webp": ("image/webp", "webp")}


def _sniff(data: bytes, declared: str) -> tuple[str, str] | None:
    if data[:3] == b"\xff\xd8\xff":
        return MEDIA["jpeg"]
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return MEDIA["png"]
    if data[:4] == b"GIF8":
        return MEDIA["gif"]
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return MEDIA["webp"]
    if b"<svg" in data[:500]:
        return MEDIA["svg"]
    for key, val in MEDIA.items():
        if key in declared.lower():
            return val
    return None


def _text(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def _title(el) -> str:
    """Текст заголовка: строки (<p>) через точку — «Часть первая. Рэдрик Шухарт»."""
    if el is None:
        return ""
    parts = [_text(p) for p in el if isinstance(p.tag, str) and p.tag == "p" and _text(p)]
    if not parts:
        return _text(el)
    out = parts[0]
    for part in parts[1:]:
        out += (" " if out[-1:] in ".!?…:;" else ". ") + part
    return out


def _person(el) -> tuple[str, str]:
    """(отображаемое имя, «Фамилия, Имя» для сортировки)."""
    first, middle, last = (_text(el.find(t)) for t in ("first-name", "middle-name", "last-name"))
    nick = _text(el.find("nickname"))
    name = " ".join(x for x in (first, middle, last) if x) or nick
    file_as = f"{last}, {' '.join(x for x in (first, middle) if x)}".strip(", ") if last else name
    return name, file_as


@dataclass
class Chapter:
    file: str
    title: str
    level: int
    body: ET.Element
    ids: set = field(default_factory=set)


class _Builder:
    def __init__(self, root: ET.Element, fallback: dict | None):
        self.root = root
        self.fb = fallback or {}
        self.binaries = {}
        for b in root.findall("binary"):
            if b.get("id"):
                self.binaries[b.get("id")] = (b.get("content-type", ""), b.text or "")
        self.images: dict[str, tuple[str, str, bytes]] = {}   # fb2 id -> (файл, media-type, данные)
        self.chapters: list[Chapter] = []
        self.toc: list[tuple[int, str, str]] = []             # (уровень, заголовок, ссылка)

    # -------------------------------------------------------------- картинки
    def image(self, href: str) -> str | None:
        key = href[1:] if href.startswith("#") else href
        if key in self.images:
            return self.images[key][0]
        raw = self.binaries.get(key)
        if not raw:
            return None
        try:
            data = base64.b64decode(re.sub(r"\s+", "", raw[1]), validate=False)
        except (binascii.Error, ValueError):
            return None
        kind = _sniff(data, raw[0])
        if not kind:
            return None
        name = f"images/img{len(self.images) + 1:03d}.{kind[1]}"
        self.images[key] = (name, kind[0], data)
        return name

    # -------------------------------------------------------- рендер в XHTML
    @staticmethod
    def _append_text(out: ET.Element, text: str | None) -> None:
        if not text:
            return
        if len(out):
            out[-1].tail = (out[-1].tail or "") + text
        else:
            out.text = (out.text or "") + text

    def _keep_id(self, el: ET.Element, out: ET.Element, chapter: Chapter) -> None:
        i = el.get("id")
        if i:
            i = re.sub(r"\s+", "_", i)
            if i not in chapter.ids:
                chapter.ids.add(i)
                out.set("id", i)

    def inline(self, el: ET.Element, out: ET.Element, chapter: Chapter) -> None:
        """Содержимое el (текст и строчные элементы) — внутрь out."""
        self._append_text(out, el.text)
        for child in el:
            tag = child.tag if isinstance(child.tag, str) else ""
            mapped = {"emphasis": "em", "strong": "strong", "strikethrough": "s", "sub": "sub",
                      "sup": "sup", "code": "code"}.get(tag)
            if mapped:
                node = ET.SubElement(out, mapped)
                self._keep_id(child, node, chapter)
                self.inline(child, node, chapter)
            elif tag == "a":
                href = child.get("href", "")
                if href.startswith("#") or href.startswith(("http://", "https://", "mailto:")):
                    node = ET.SubElement(out, "a", href=href)
                    if child.get("type") == "note":
                        node.set("class", "noteref")
                        node.set("epub:type", "noteref")
                    self.inline(child, node, chapter)
                else:
                    node = ET.SubElement(out, "span")
                    self.inline(child, node, chapter)
            elif tag == "image":
                src = self.image(child.get("href", ""))
                if src:
                    ET.SubElement(out, "img", src=src, alt=child.get("alt", ""))
            else:   # неизвестный строчный элемент — только текст
                node = ET.SubElement(out, "span")
                self._keep_id(child, node, chapter)
                self.inline(child, node, chapter)
            self._append_text(out, child.tail)

    def block(self, el: ET.Element, out: ET.Element, chapter: Chapter, depth: int) -> None:
        tag = el.tag if isinstance(el.tag, str) else ""
        if tag == "p":
            node = ET.SubElement(out, "p")
            self._keep_id(el, node, chapter)
            self.inline(el, node, chapter)
        elif tag == "empty-line":
            ET.SubElement(out, "p", {"class": "empty-line"}).text = " "
        elif tag == "title":
            h = ET.SubElement(out, f"h{min(depth + 1, 6)}")
            self._keep_id(el, h, chapter)
            first = True
            for p in el:
                if not isinstance(p.tag, str) or p.tag == "empty-line":
                    continue
                if not first:
                    ET.SubElement(h, "br")
                first = False
                self.inline(p, h, chapter)
            if first:
                self.inline(el, h, chapter)
        elif tag == "subtitle":
            node = ET.SubElement(out, "p", {"class": "subtitle"})
            self._keep_id(el, node, chapter)
            self.inline(el, node, chapter)
        elif tag in ("section", "annotation"):
            node = ET.SubElement(out, "div", {"class": tag})
            self._keep_id(el, node, chapter)
            for child in el:
                self.block(child, node, chapter, depth + 1 if tag == "section" else depth)
        elif tag in ("epigraph", "cite"):
            node = ET.SubElement(out, "blockquote", {"class": tag})
            self._keep_id(el, node, chapter)
            for child in el:
                self.block(child, node, chapter, depth)
        elif tag == "text-author":
            node = ET.SubElement(out, "p", {"class": "text-author"})
            self.inline(el, node, chapter)
        elif tag in ("poem", "stanza"):
            node = ET.SubElement(out, "div", {"class": tag})
            self._keep_id(el, node, chapter)
            for child in el:
                if child.tag == "title":
                    t = ET.SubElement(node, "p", {"class": "subtitle"})
                    for p in child:
                        self.inline(p, t, chapter)
                else:
                    self.block(child, node, chapter, depth)
        elif tag == "v":
            node = ET.SubElement(out, "p", {"class": "v"})
            self._keep_id(el, node, chapter)
            self.inline(el, node, chapter)
        elif tag == "image":
            src = self.image(el.get("href", ""))
            if src:
                node = ET.SubElement(out, "div", {"class": "image"})
                self._keep_id(el, node, chapter)
                ET.SubElement(node, "img", src=src, alt=el.get("alt", "") or el.get("title", ""))
        elif tag == "table":
            table = ET.SubElement(out, "table")
            self._keep_id(el, table, chapter)
            for tr in el.findall("tr"):
                row = ET.SubElement(table, "tr")
                for cell in tr:
                    if cell.tag in ("td", "th"):
                        c = ET.SubElement(row, cell.tag)
                        for attr in ("colspan", "rowspan"):
                            if cell.get(attr, "").isdigit():
                                c.set(attr, cell.get(attr))
                        self.inline(cell, c, chapter)
        else:   # неизвестный блок — обходим детей, текст — абзацем
            if (el.text or "").strip():
                self._append_text(ET.SubElement(out, "p"), el.text.strip())
            for child in el:
                self.block(child, out, chapter, depth)

    # ---------------------------------------------------------------- главы
    def _new_chapter(self, title: str, level: int) -> Chapter:
        ch = Chapter(f"ch{len(self.chapters) + 1:03d}.xhtml", title, level, ET.Element("body"))
        self.chapters.append(ch)
        if title:
            self.toc.append((level, title, ch.file))
        return ch

    def body(self, body: ET.Element) -> None:
        intro = [c for c in body if c.tag != "section"]
        sections = [c for c in body if c.tag == "section"]
        if intro or not sections:
            ch = self._new_chapter(_title(body.find("title")) if not sections else "", 1)
            for child in intro:
                self.block(child, ch.body, ch, 0)
            if not sections and not len(ch.body):
                self.chapters.remove(ch)
        for s in sections:
            self.section(s, 1)

    def section(self, sec: ET.Element, level: int) -> None:
        subs = [c for c in sec if c.tag == "section"]
        size = len("".join(sec.itertext()))
        title = _title(sec.find("title"))
        if subs and (level < SPLIT_DEPTH or size > BIG_SECTION):
            # Заголовок части и текст до первой подглавы — отдельный файл, подглавы — дальше.
            ch = self._new_chapter(title, level)
            wrap = ET.SubElement(ch.body, "div", {"class": "section"})
            self._keep_id(sec, wrap, ch)
            for child in sec:
                if child.tag == "section":
                    break
                self.block(child, wrap, ch, level)
            idx = list(sec).index(subs[0])
            rest = list(sec)[idx:]
            for child in rest:
                if child.tag == "section":
                    self.section(child, level + 1)
                else:   # текст между подглавами — в последний файл
                    self.block(child, self.chapters[-1].body, self.chapters[-1], level + 1)
        else:
            ch = self._new_chapter(title, level)
            self.block(sec, ch.body, ch, level - 1)
            if title:
                # подзаголовки внутри главы — тоже в оглавление
                for sub in subs:
                    st = _title(sub.find("title"))
                    if st and sub.get("id"):
                        anchor = re.sub(r"\s+", "_", sub.get("id"))
                        self.toc.append((level + 1, st, f"{ch.file}#{anchor}"))

    def notes(self, body: ET.Element) -> Chapter:
        ch = Chapter("notes.xhtml", _title(body.find("title")) or "Примечания", 1, ET.Element("body"))
        sec = ET.SubElement(ch.body, "section")
        sec.set("epub:type", "footnotes")
        title = body.find("title")
        if title is not None:
            self.block(title, sec, ch, 0)
        for s in body.findall("section"):
            note = ET.SubElement(sec, "aside", {"class": "footnote"})
            note.set("epub:type", "footnote")
            self._keep_id(s, note, ch)
            for child in s:
                if child.tag == "title":   # номер сноски — жирным, без заголовка
                    p = ET.SubElement(note, "p")
                    b = ET.SubElement(p, "strong")
                    for tp in child:
                        self.inline(tp, b, ch)
                else:
                    self.block(child, note, ch, 1)
        self.chapters.append(ch)
        self.toc.append((1, ch.title, ch.file))
        return ch


def _xhtml(title: str, body: ET.Element, lang: str) -> bytes:
    html = ET.Element("html", {"xmlns": XHTML_NS, "xmlns:epub": EPUB_NS, "xml:lang": lang, "lang": lang})
    head = ET.SubElement(html, "head")
    ET.SubElement(head, "meta", charset="utf-8")
    ET.SubElement(head, "title").text = title or " "
    ET.SubElement(head, "link", rel="stylesheet", type="text/css", href="style.css")
    body.tag = "body"
    html.append(body)
    return (b'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            + ET.tostring(html, encoding="utf-8", short_empty_elements=True).split(b"?>", 1)[-1].lstrip())


def _fix_links(chapters: list[Chapter]) -> None:
    where = {}
    for ch in chapters:
        for i in ch.ids:
            where.setdefault(i, ch.file)
    for ch in chapters:
        for a in ch.body.iter("a"):
            href = a.get("href", "")
            if href.startswith("#"):
                target = where.get(href[1:])
                if target is None:
                    del a.attrib["href"]
                elif target != ch.file:
                    a.set("href", f"{target}{href}")


def _w3c_date(value: str) -> str | None:
    m = re.search(r"\b(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?\b", value or "")
    if not m:
        return None
    return "-".join(x for x in m.groups() if x)


def convert(data: bytes, fallback: dict | None = None) -> bytes:
    """FB2 (байты) → EPUB (байты). fallback — данные из каталога на случай пустых полей."""
    root = fb2.parse(data)
    fb = fallback or {}
    b = _Builder(root, fb)
    ti = root.find("description/title-info")
    ti = ti if ti is not None else ET.Element("title-info")
    pi = root.find("description/publish-info")
    di = root.find("description/document-info")

    title = _text(ti.find("book-title")) or fb.get("title") or "Без названия"
    authors = [_person(a) for a in ti.findall("author")]
    authors = [a for a in authors if a[0]] or [(x.strip(), x.strip()) for x in
                                              (fb.get("authors") or "").split(",") if x.strip()]
    translators = [p for p in (_person(t) for t in ti.findall("translator")) if p[0]]
    lang = (_text(ti.find("lang")) or fb.get("lang") or "ru").lower()[:8]
    lang = lang if re.fullmatch(r"[a-z]{2,3}(-[a-z0-9]+)*", lang) else "ru"
    seq = ti.find("sequence")
    series = (seq.get("name") if seq is not None else "") or fb.get("series") or ""
    serno = (seq.get("number") if seq is not None else "") or str(fb.get("serno") or "")
    serno = serno if re.fullmatch(r"\d+(\.\d+)?", serno or "") else ""
    genres = [genre_info(_text(g))[1] for g in ti.findall("genre") if _text(g)]
    publisher = _text(pi.find("publisher")) if pi is not None else ""
    year = _text(pi.find("year")) if pi is not None else ""
    isbn = _text(pi.find("isbn")) if pi is not None else ""
    date = _w3c_date(year) or _w3c_date(_text(ti.find("date")))
    doc_id = _text(di.find("id")) if di is not None else ""
    book_uuid = uuid.uuid5(uuid.NAMESPACE_URL, "homelib:" + (doc_id or hashlib.sha1(data).hexdigest()))

    # обложка
    cover_file = None
    img = ti.find("coverpage/image")
    if img is not None:
        cover_file = b.image(img.get("href", ""))

    # титульная страница
    tp = ET.Element("body")
    box = ET.SubElement(tp, "div", {"class": "titlepage"})
    ET.SubElement(box, "h1").text = title
    if authors:
        ET.SubElement(box, "p", {"class": "authors"}).text = ", ".join(a[0] for a in authors)
    if series:
        ET.SubElement(box, "p", {"class": "series"}).text = series + (f" #{serno}" if serno else "")
    info = [x for x in (("Перевод: " + ", ".join(t[0] for t in translators)) if translators else "",
                        ", ".join(x for x in (publisher, year) if x), ("ISBN " + isbn) if isbn else "") if x]
    if info:
        inf = ET.SubElement(box, "div", {"class": "info"})
        for line in info:
            ET.SubElement(inf, "p").text = line
    ann = ti.find("annotation")
    titlepage = Chapter("titlepage.xhtml", title, 1, tp)
    if ann is not None:
        a = ET.SubElement(box, "div", {"class": "annotation"})
        for child in ann:
            b.block(child, a, titlepage, 1)

    # текст и примечания
    notes_chapter = None
    for body in root.findall("body"):
        if body.get("name") in ("notes", "comments", "footnotes"):
            notes_chapter = b.notes(body)
        else:
            b.body(body)
    if not [c for c in b.chapters if c is not notes_chapter]:
        ch = b._new_chapter(title, 1)
        ET.SubElement(ch.body, "p").text = " "
    if notes_chapter is not None:   # примечания — в конец
        b.chapters.remove(notes_chapter)
        b.chapters.append(notes_chapter)
    all_pages = [titlepage] + b.chapters
    _fix_links(all_pages)

    # ---------------------------------------------------------------- сборка
    out = io.BytesIO()
    z = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
    z.writestr("META-INF/container.xml",
               '<?xml version="1.0" encoding="utf-8"?>\n<container version="1.0" '
               'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
               '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
               '</rootfiles></container>')
    z.writestr("OEBPS/style.css", CSS)
    manifest = [("css", "style.css", "text/css", "")]
    spine = []
    if cover_file:
        cv = ET.Element("body")
        d = ET.SubElement(cv, "div", {"class": "cover"})
        ET.SubElement(d, "img", src=cover_file, alt="Обложка")
        z.writestr("OEBPS/cover.xhtml", _xhtml("Обложка", cv, lang))
        manifest.append(("cover", "cover.xhtml", "application/xhtml+xml", ""))
        spine.append("cover")
    for i, page in enumerate(all_pages):
        pid = "titlepage" if page is titlepage else ("notes" if page is notes_chapter else f"c{i:03d}")
        z.writestr(f"OEBPS/{page.file}", _xhtml(page.title or title, page.body, lang))
        manifest.append((pid, page.file, "application/xhtml+xml", ""))
        spine.append(pid)
    for key, (name, media, raw) in b.images.items():
        z.writestr(f"OEBPS/{name}", raw, compress_type=zipfile.ZIP_STORED)
        props = "cover-image" if name == cover_file else ""
        manifest.append(("cover-image" if props else "i" + name.split("/")[-1].split(".")[0],
                         name, media, props))

    toc = _normalize(b.toc or [(1, title, all_pages[1].file)])
    z.writestr("OEBPS/nav.xhtml", _nav(toc, title, lang, cover_file is not None, all_pages[1].file))
    manifest.append(("nav", "nav.xhtml", "application/xhtml+xml", "nav"))
    z.writestr("OEBPS/toc.ncx", _ncx(toc, title, str(book_uuid)))
    manifest.append(("ncx", "toc.ncx", "application/x-dtbncx+xml", ""))

    z.writestr("OEBPS/content.opf", _opf(
        book_uuid=str(book_uuid), title=title, lang=lang, authors=authors, translators=translators,
        annotation=_text(ann), genres=genres, publisher=publisher, date=date, isbn=isbn,
        series=series, serno=serno, cover=cover_file is not None, manifest=manifest, spine=spine))
    z.close()
    return out.getvalue()


def _normalize(toc):
    """Уровни оглавления без «прыжков»: каждый следующий не глубже предыдущего + 1."""
    out, prev = [], 0
    for level, text, href in toc:
        level = max(1, min(level, prev + 1))
        out.append((level, text or "\u2014", href))
        prev = level
    return out


def _nav(toc, title, lang, has_cover, start) -> bytes:
    body = ET.Element("body")
    nav = ET.SubElement(body, "nav", id="toc")
    nav.set("epub:type", "toc")
    ET.SubElement(nav, "h1").text = "Оглавление"
    stack = [ET.SubElement(nav, "ol")]   # stack[k] — список пунктов уровня k+1
    lis: list[ET.Element] = []           # последний пункт каждого уровня
    for level, text, href in toc:
        del stack[level:]
        if len(stack) < level:
            stack.append(ET.SubElement(lis[level - 2], "ol"))
        li = ET.SubElement(stack[level - 1], "li")
        ET.SubElement(li, "a", href=href).text = text
        del lis[level - 1:]
        lis.append(li)
    land = ET.SubElement(body, "nav", hidden="hidden")
    land.set("epub:type", "landmarks")
    ol = ET.SubElement(land, "ol")
    if has_cover:
        a = ET.SubElement(ET.SubElement(ol, "li"), "a", href="cover.xhtml")
        a.set("epub:type", "cover")
        a.text = "Обложка"
    a = ET.SubElement(ET.SubElement(ol, "li"), "a", href=start)
    a.set("epub:type", "bodymatter")
    a.text = "Начало"
    return _xhtml(title, body, lang)


def _ncx(toc, title, book_uuid) -> bytes:
    ncx = ET.Element("ncx", {"xmlns": "http://www.daisy.org/z3986/2005/ncx/", "version": "2005-1"})
    head = ET.SubElement(ncx, "head")
    for name, content in (("dtb:uid", f"urn:uuid:{book_uuid}"), ("dtb:depth", str(max(l for l, _, _ in toc))),
                          ("dtb:totalPageCount", "0"), ("dtb:maxPageNumber", "0")):
        ET.SubElement(head, "meta", name=name, content=content)
    ET.SubElement(ET.SubElement(ncx, "docTitle"), "text").text = title
    nav_map = ET.SubElement(ncx, "navMap")
    stack = [(0, nav_map)]
    for n, (level, text, href) in enumerate(toc, 1):
        while len(stack) > 1 and level <= stack[-1][0]:
            stack.pop()
        point = ET.SubElement(stack[-1][1], "navPoint", id=f"np{n}", playOrder=str(n))
        ET.SubElement(ET.SubElement(point, "navLabel"), "text").text = text
        ET.SubElement(point, "content", src=href)
        stack.append((level, point))
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(ncx, encoding="utf-8").split(b"?>", 1)[-1].lstrip()


def _opf(*, book_uuid, title, lang, authors, translators, annotation, genres, publisher, date, isbn,
         series, serno, cover, manifest, spine) -> bytes:
    pkg = ET.Element("package", {"xmlns": "http://www.idpf.org/2007/opf", "version": "3.0",
                                 "unique-identifier": "bookid", "xml:lang": lang})
    md = ET.SubElement(pkg, "metadata", {"xmlns:dc": "http://purl.org/dc/elements/1.1/",
                                         "xmlns:opf": "http://www.idpf.org/2007/opf"})
    ET.SubElement(md, "dc:identifier", id="bookid").text = f"urn:uuid:{book_uuid}"
    ET.SubElement(md, "dc:title").text = title
    ET.SubElement(md, "dc:language").text = lang
    for i, (name, file_as) in enumerate(authors, 1):
        ET.SubElement(md, "dc:creator", id=f"aut{i}").text = name
        ET.SubElement(md, "meta", refines=f"#aut{i}", property="role", scheme="marc:relators").text = "aut"
        ET.SubElement(md, "meta", refines=f"#aut{i}", property="file-as").text = file_as
    for i, (name, _) in enumerate(translators, 1):
        ET.SubElement(md, "dc:contributor", id=f"trl{i}").text = name
        ET.SubElement(md, "meta", refines=f"#trl{i}", property="role", scheme="marc:relators").text = "trl"
    if annotation:
        ET.SubElement(md, "dc:description").text = annotation
    for g in dict.fromkeys(genres):
        ET.SubElement(md, "dc:subject").text = g
    if publisher:
        ET.SubElement(md, "dc:publisher").text = publisher
    if date:
        ET.SubElement(md, "dc:date").text = date
    if isbn:
        ET.SubElement(md, "dc:source").text = f"urn:isbn:{isbn}"
    ET.SubElement(md, "meta", property="dcterms:modified").text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if series:
        ET.SubElement(md, "meta", property="belongs-to-collection", id="series").text = series
        ET.SubElement(md, "meta", refines="#series", property="collection-type").text = "series"
        if serno:
            ET.SubElement(md, "meta", refines="#series", property="group-position").text = serno
        ET.SubElement(md, "meta", name="calibre:series", content=series)
        if serno:
            ET.SubElement(md, "meta", name="calibre:series_index", content=serno)
    if cover:
        ET.SubElement(md, "meta", name="cover", content="cover-image")
    man = ET.SubElement(pkg, "manifest")
    for mid, href, media, props in manifest:
        item = ET.SubElement(man, "item", id=mid, href=href, **{"media-type": media})
        if props:
            item.set("properties", props)
    sp = ET.SubElement(pkg, "spine", toc="ncx")
    for mid in spine:
        ET.SubElement(sp, "itemref", idref=mid)
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(pkg, encoding="utf-8").split(b"?>", 1)[-1].lstrip()
