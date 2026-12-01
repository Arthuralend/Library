"""Метаданные торрента (.torrent, magnet-ссылки)."""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

from .bencode import BencodeError, decode, encode, top_level_span


@dataclass
class FileEntry:
    path: str       # путь внутри торрента через «/», включая корневую папку
    length: int
    offset: int     # смещение в общем потоке байтов торрента
    pad: bool = False

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


def _text(d: dict, key: bytes) -> str:
    raw = d.get(key + b".utf-8", d.get(key, b""))
    if isinstance(raw, bytes):
        for enc in ("utf-8", "cp1251"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", "replace")
    return str(raw)


def _path(d: dict) -> list[str]:
    parts = d.get(b"path.utf-8") or d.get(b"path") or []
    out = []
    for p in parts:
        try:
            out.append(p.decode("utf-8"))
        except UnicodeDecodeError:
            out.append(p.decode("cp1251", "replace"))
    return out


class Metainfo:
    def __init__(self, info_bytes: bytes, trackers: list[str] | None = None):
        self.info_bytes = bytes(info_bytes)
        self.info_hash = hashlib.sha1(self.info_bytes).digest()
        info = decode(self.info_bytes)
        if not isinstance(info, dict):
            raise BencodeError("info — не словарь")
        self.name = _text(info, b"name") or self.info_hash.hex()
        self.piece_length = int(info[b"piece length"])
        pieces = info[b"pieces"]
        if len(pieces) % 20:
            raise BencodeError("неверная длина хешей кусков")
        self.piece_hashes = [pieces[i:i + 20] for i in range(0, len(pieces), 20)]
        self.files: list[FileEntry] = []
        offset = 0
        if b"files" in info:
            for f in info[b"files"]:
                length = int(f[b"length"])
                attr = f.get(b"attr", b"")
                path = "/".join([self.name] + _path(f))
                self.files.append(FileEntry(path, length, offset, pad=b"p" in attr))
                offset += length
        else:
            length = int(info[b"length"])
            self.files.append(FileEntry(self.name, length, 0))
            offset = length
        self.total_length = offset
        self.trackers = list(dict.fromkeys(trackers or []))

    @property
    def hex(self) -> str:
        return self.info_hash.hex()

    @property
    def num_pieces(self) -> int:
        return len(self.piece_hashes)

    def piece_size(self, index: int) -> int:
        if index == self.num_pieces - 1:
            return self.total_length - self.piece_length * index or self.piece_length
        return self.piece_length

    def pieces_for(self, offset: int, length: int) -> range:
        """Номера кусков, покрывающих [offset, offset+length) общего потока."""
        if length <= 0:
            return range(0)
        first = offset // self.piece_length
        last = (offset + length - 1) // self.piece_length
        return range(first, last + 1)

    def to_torrent_bytes(self) -> bytes:
        head = b"d"
        if self.trackers:
            head += encode(b"announce") + encode(self.trackers[0])
            head += encode(b"announce-list") + encode([[t] for t in self.trackers])
        return head + encode(b"info") + self.info_bytes + b"e"

    @classmethod
    def from_torrent_bytes(cls, data: bytes) -> "Metainfo":
        top = decode(data)
        if not isinstance(top, dict) or b"info" not in top:
            raise BencodeError("это не .torrent файл")
        start, end = top_level_span(data, b"info")
        trackers = []
        if isinstance(top.get(b"announce"), bytes):
            trackers.append(top[b"announce"].decode("utf-8", "replace"))
        for tier in top.get(b"announce-list", []) or []:
            if isinstance(tier, list):
                trackers += [t.decode("utf-8", "replace") for t in tier if isinstance(t, bytes)]
        return cls(data[start:end], [t.strip() for t in trackers if t.strip()])


@dataclass
class Magnet:
    info_hash: bytes
    name: str
    trackers: list[str]

    @property
    def hex(self) -> str:
        return self.info_hash.hex()


def parse_magnet(uri: str) -> Magnet:
    parts = urlsplit(uri.strip())
    if parts.scheme != "magnet":
        raise ValueError("это не magnet-ссылка")
    q = parse_qs(parts.query)
    for xt in q.get("xt", []):
        if xt.lower().startswith("urn:btih:"):
            h = xt[9:]
            if len(h) == 40:
                info_hash = bytes.fromhex(h)
            elif len(h) == 32:
                info_hash = base64.b32decode(h.upper())
            else:
                raise ValueError("неверный btih в magnet-ссылке")
            name = unquote(q.get("dn", [""])[0])
            return Magnet(info_hash, name, q.get("tr", []))
    raise ValueError("в magnet-ссылке нет btih (поддерживаются торренты v1 и гибридные)")
