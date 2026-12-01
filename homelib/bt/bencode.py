"""Bencode — формат данных BitTorrent."""
from __future__ import annotations


class BencodeError(ValueError):
    pass


def decode_prefix(data: bytes, start: int = 0):
    """Декодирует одно значение, начиная с start. Возвращает (значение, конец)."""
    return _decode(data, start)


def decode(data: bytes):
    value, end = _decode(data, 0)
    if end != len(data):
        raise BencodeError("лишние данные после значения")
    return value


def _decode(data: bytes, i: int):
    try:
        c = data[i:i + 1]
        if c == b"i":
            end = data.index(b"e", i)
            return int(data[i + 1:end]), end + 1
        if c == b"l":
            i += 1
            items = []
            while data[i:i + 1] != b"e":
                v, i = _decode(data, i)
                items.append(v)
            return items, i + 1
        if c == b"d":
            i += 1
            d = {}
            while data[i:i + 1] != b"e":
                k, i = _decode(data, i)
                if not isinstance(k, bytes):
                    raise BencodeError("ключ словаря не строка")
                v, i = _decode(data, i)
                d[k] = v
            return d, i + 1
        if c.isdigit():
            colon = data.index(b":", i)
            n = int(data[i:colon])
            start = colon + 1
            if start + n > len(data):
                raise BencodeError("строка обрезана")
            return data[start:start + n], start + n
    except (ValueError, IndexError) as exc:
        raise BencodeError(str(exc)) from None
    raise BencodeError(f"неожиданный байт на позиции {i}")


def encode(obj) -> bytes:
    if isinstance(obj, bool):
        obj = int(obj)
    if isinstance(obj, int):
        return b"i%de" % obj
    if isinstance(obj, str):
        obj = obj.encode("utf-8")
    if isinstance(obj, (bytes, bytearray)):
        return b"%d:" % len(obj) + bytes(obj)
    if isinstance(obj, (list, tuple)):
        return b"l" + b"".join(encode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted((k.encode() if isinstance(k, str) else k, v) for k, v in obj.items())
        return b"d" + b"".join(encode(k) + encode(v) for k, v in items) + b"e"
    raise TypeError(f"нельзя закодировать {type(obj).__name__}")


def top_level_span(data: bytes, key: bytes) -> tuple[int, int] | None:
    """Границы «сырого» значения ключа в словаре верхнего уровня (для info_hash)."""
    if data[:1] != b"d":
        raise BencodeError("ожидался словарь")
    i = 1
    while data[i:i + 1] != b"e":
        k, i = _decode(data, i)
        start = i
        _, i = _decode(data, i)
        if k == key:
            return start, i
    return None
