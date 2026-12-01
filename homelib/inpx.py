"""Парсер файлов INPX (индексы библиотек Либрусек / Флибуста и т.п.).

INPX — это ZIP-архив, внутри которого:
  * *.inp           — по одному на архив с книгами (имя .inp == имя .zip с книгами);
  * collection.info — название коллекции, имя файла, тип, описание;
  * version.info    — версия (обычно дата) индекса;
  * structure.info  — (необязательно) порядок полей в строках .inp.

Каждая строка .inp — запись о книге, поля разделены символом 0x04.
"""
from __future__ import annotations

import os
import zipfile
from dataclasses import dataclass, field
from typing import Iterator

FIELD_SEP = "\x04"

DEFAULT_STRUCTURE = [
    "AUTHOR", "GENRE", "TITLE", "SERIES", "SERNO", "FILE", "SIZE",
    "LIBID", "DEL", "EXT", "DATE", "LANG", "LIBRATE", "KEYWORDS",
]


@dataclass
class Author:
    last: str = ""
    first: str = ""
    middle: str = ""

    @property
    def full_name(self) -> str:
        return " ".join(p for p in (self.last, self.first, self.middle) if p)


@dataclass
class BookRecord:
    authors: list[Author] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    title: str = ""
    series: str = ""
    serno: int = 0
    file: str = ""
    size: int = 0
    libid: str = ""
    deleted: bool = False
    ext: str = "fb2"
    date: str = ""
    lang: str = ""
    rating: int = 0
    keywords: str = ""
    folder: str = ""      # имя zip-архива с книгой (относительно папки библиотеки)
    insno: int = 0


@dataclass
class CollectionInfo:
    name: str = ""
    file_name: str = ""
    kind: int = 0
    description: str = ""
    version: str = ""
    structure: list[str] = field(default_factory=lambda: list(DEFAULT_STRUCTURE))


def _to_int(value: str) -> int:
    value = value.strip()
    if not value:
        return 0
    try:
        return int(value)
    except ValueError:
        digits = "".join(ch for ch in value if ch.isdigit())
        return int(digits) if digits else 0


def parse_authors(raw: str) -> list[Author]:
    """'Толстой,Лев,Николаевич:Чехов,Антон,Павлович:' -> [Author, Author]."""
    result = []
    for chunk in raw.split(":"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = [p.strip() for p in chunk.split(",")]
        parts += [""] * (3 - len(parts))
        author = Author(parts[0], parts[1], ",".join(parts[2:]).strip(", "))
        if author.full_name:
            result.append(author)
    return result


def parse_genres(raw: str) -> list[str]:
    return [g.strip() for g in raw.split(":") if g.strip()]


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_line(line: str, structure: list[str], archive_name: str) -> BookRecord | None:
    values = line.rstrip("\r\n").split(FIELD_SEP)
    if len(values) < 3:
        return None
    rec = BookRecord(folder=archive_name)
    for name, value in zip(structure, values):
        name = name.upper()
        if name == "AUTHOR":
            rec.authors = parse_authors(value)
        elif name == "GENRE":
            rec.genres = parse_genres(value)
        elif name == "TITLE":
            rec.title = value.strip()
        elif name == "SERIES":
            rec.series = value.strip()
        elif name == "SERNO":
            rec.serno = _to_int(value)
        elif name == "FILE":
            rec.file = value.strip()
        elif name == "SIZE":
            rec.size = _to_int(value)
        elif name == "LIBID":
            rec.libid = value.strip()
        elif name == "DEL":
            rec.deleted = value.strip() == "1"
        elif name == "EXT":
            rec.ext = value.strip().lstrip(".").lower() or "fb2"
        elif name == "DATE":
            rec.date = value.strip()
        elif name == "LANG":
            rec.lang = value.strip().lower()
        elif name in ("LIBRATE", "RATE"):
            rec.rating = _to_int(value)
        elif name == "KEYWORDS":
            rec.keywords = value.strip()
        elif name == "FOLDER":
            if value.strip():
                rec.folder = value.strip()
        elif name == "INSNO":
            rec.insno = _to_int(value)
    if not rec.file:
        return None
    if not rec.title:
        rec.title = rec.file
    return rec


class InpxFile:
    def __init__(self, path: str):
        self.path = path
        self._zip = zipfile.ZipFile(path)
        self.info = self._read_info()

    def close(self) -> None:
        self._zip.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _read_text(self, name: str) -> str | None:
        for item in self._zip.namelist():
            if item.lower() == name:
                return _decode(self._zip.read(item))
        return None

    def _read_info(self) -> CollectionInfo:
        info = CollectionInfo()
        text = self._read_text("collection.info")
        if text:
            lines = [l.strip() for l in text.splitlines()]
            lines += [""] * 4
            info.name, info.file_name = lines[0], lines[1]
            info.kind = _to_int(lines[2])
            info.description = "\n".join(l for l in lines[3:] if l)
        if not info.name:
            info.name = os.path.splitext(os.path.basename(self.path))[0]
        version = self._read_text("version.info")
        if version:
            info.version = version.strip()
        structure = self._read_text("structure.info")
        if structure:
            fields = [f.strip().upper() for f in structure.strip().split(";") if f.strip()]
            if fields:
                info.structure = fields
        return info

    def inp_names(self) -> list[str]:
        return sorted(n for n in self._zip.namelist() if n.lower().endswith(".inp"))

    def records(self) -> Iterator[BookRecord]:
        for name in self.inp_names():
            base = os.path.basename(name)
            archive = os.path.splitext(base)[0] + ".zip"
            text = _decode(self._zip.read(name))
            for line in text.split("\n"):
                if not line.strip():
                    continue
                rec = parse_line(line, self.info.structure, archive)
                if rec is not None:
                    yield rec
