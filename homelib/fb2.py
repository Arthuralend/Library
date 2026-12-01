"""Работа с FB2: аннотация, обложка, преобразование в HTML для чтения."""
from __future__ import annotations

import base64
import html
import re
import xml.etree.ElementTree as ET


def _strip_ns(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
        for key in list(el.attrib):
            if "}" in key:
                el.attrib[key.split("}", 1)[1]] = el.attrib.pop(key)
    return root


def parse(data: bytes) -> ET.Element:
    try:
        return _strip_ns(ET.fromstring(data))
    except ET.ParseError:
        # Частая проблема — мусорные управляющие символы или неизвестные сущности.
        text = data.decode(_guess_encoding(data), errors="replace")
        text = re.sub(r"^<\?xml[^>]*\?>", "", text.lstrip("﻿").lstrip())
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        text = re.sub(r"&(?!(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", text)
        return _strip_ns(ET.fromstring(text))


def _guess_encoding(data: bytes) -> str:
    m = re.search(rb'encoding\s*=\s*["\']([\w-]+)', data[:200])
    enc = m.group(1).decode("ascii") if m else "utf-8"
    try:
        "".encode(enc)
        return enc
    except LookupError:
        return "utf-8"


def _text(el: ET.Element | None) -> str:
    if el is None:
        return ""
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def binaries(root: ET.Element) -> dict[str, tuple[str, str]]:
    result = {}
    for b in root.findall("binary"):
        if b.get("id"):
            result[b.get("id")] = (b.get("content-type", "image/jpeg"), re.sub(r"\s+", "", b.text or ""))
    return result


def _href_id(el: ET.Element) -> str:
    href = el.get("href") or ""
    return href[1:] if href.startswith("#") else ""


def description(data: bytes) -> dict:
    """Метаданные книги: аннотация (HTML), обложка, издательство и т.д."""
    root = parse(data)
    desc = root.find("description")
    result: dict = {"annotation": "", "cover": None}
    if desc is None:
        return result
    ti = desc.find("title-info")
    if ti is not None:
        ann = ti.find("annotation")
        if ann is not None:
            result["annotation"] = "".join(_render(child, 0, {}) for child in ann)
        result["keywords"] = _text(ti.find("keywords"))
        result["book_date"] = _text(ti.find("date"))
        result["src_lang"] = _text(ti.find("src-lang"))
        translators = []
        for t in ti.findall("translator"):
            translators.append(" ".join(
                x for x in (_text(t.find("first-name")), _text(t.find("middle-name")),
                            _text(t.find("last-name"))) if x))
        result["translators"] = [t for t in translators if t]
        img = ti.find("coverpage/image")
        if img is not None and _href_id(img):
            binary = binaries(root).get(_href_id(img))
            if binary and binary[1]:
                result["cover"] = {"content_type": binary[0], "data": binary[1]}
    pi = desc.find("publish-info")
    if pi is not None:
        result["publisher"] = _text(pi.find("publisher"))
        result["city"] = _text(pi.find("city"))
        result["year"] = _text(pi.find("year"))
        result["isbn"] = _text(pi.find("isbn"))
    return result


def description_from_head(head: bytes) -> dict:
    """Описание по началу файла (до </description>) — без текста книги и обложки."""
    end = head.find(b"</description>")
    if end < 0:
        raise ValueError("в начале файла нет описания книги")
    m = re.search(rb"<(?:\w+:)?FictionBook\b", head)
    close = b"</" + (m.group(0)[1:].split(b"FictionBook")[0] if m else b"") + b"FictionBook>"
    info = description(head[:end + len(b"</description>")] + close)
    info.pop("cover", None)
    return info


def cover_bytes(data: bytes) -> tuple[str, bytes] | None:
    info = description(data)
    cover = info.get("cover")
    if not cover:
        return None
    try:
        return cover["content_type"], base64.b64decode(cover["data"])
    except ValueError:
        return None


SIMPLE_TAGS = {
    "emphasis": "em", "strong": "strong", "strikethrough": "s", "sub": "sub",
    "sup": "sup", "code": "code", "table": "table", "tr": "tr", "td": "td", "th": "th",
}


def _render(el: ET.Element, depth: int, images: dict[str, tuple[str, str]]) -> str:
    tag = el.tag if isinstance(el.tag, str) else ""
    inner = html.escape(el.text or "")
    for child in el:
        inner += _render(child, depth + (1 if tag == "section" else 0), images)
        inner += html.escape(child.tail or "")
    if tag == "p":
        return f"<p>{inner}</p>"
    if tag in SIMPLE_TAGS:
        t = SIMPLE_TAGS[tag]
        return f"<{t}>{inner}</{t}>"
    if tag == "empty-line":
        return "<br>"
    if tag == "title":
        level = min(depth + 2, 6)
        return f'<h{level} class="title">{inner}</h{level}>'
    if tag == "subtitle":
        return f'<h5 class="subtitle">{inner}</h5>'
    if tag == "section":
        sid = html.escape(el.get("id", ""))
        return f'<section id="{sid}">{inner}</section>' if sid else f"<section>{inner}</section>"
    if tag in ("epigraph", "cite"):
        return f'<blockquote class="{tag}">{inner}</blockquote>'
    if tag == "text-author":
        return f'<div class="text-author">{inner}</div>'
    if tag in ("poem", "stanza"):
        return f'<div class="{tag}">{inner}</div>'
    if tag == "v":
        return f'<div class="v">{inner}</div>'
    if tag == "a":
        href = el.get("href", "")
        cls = ' class="note"' if el.get("type") == "note" else ""
        if href.startswith("#"):
            return f'<a href="{html.escape(href)}"{cls}>{inner}</a>'
        if href.startswith(("http://", "https://")):
            return f'<a href="{html.escape(href)}" target="_blank" rel="noopener">{inner}</a>'
        return inner
    if tag == "image":
        binary = images.get(_href_id(el))
        if binary and binary[1]:
            ctype = binary[0] if binary[0].startswith("image/") else "image/jpeg"
            return f'<img src="data:{html.escape(ctype)};base64,{binary[1]}" alt="">'
        return ""
    if tag == "body":
        name = el.get("name")
        cls = "notes" if name in ("notes", "comments") else "main"
        return f'<div class="fb2-body {cls}">{inner}</div>'
    return inner


def to_html(data: bytes) -> dict:
    """Текст книги в HTML (без <html>/<head>) + заголовок."""
    root = parse(data)
    images = binaries(root)
    title = _text(root.find("description/title-info/book-title"))
    authors = []
    for a in root.findall("description/title-info/author"):
        name = " ".join(x for x in (_text(a.find("first-name")), _text(a.find("middle-name")),
                                    _text(a.find("last-name"))) if x)
        if name:
            authors.append(name)
    body = "".join(_render(b, 0, images) for b in root.findall("body"))
    return {"title": title, "authors": authors, "html": body}
