"""Хранилище скачанных кусков по их SHA1.

Ключ — хеш содержимого, поэтому при обновлении торрента (новая версия раздачи с теми же
файлами) уже скачанные куски подхватываются автоматически.
"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict


class PieceStore:
    def __init__(self, directory: str, memory_pieces: int = 6):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)
        self._mem: OrderedDict[bytes, bytes] = OrderedDict()
        self._mem_size = memory_pieces
        self._lock = threading.Lock()

    def _path(self, digest: bytes) -> str:
        h = digest.hex()
        return os.path.join(self.dir, h[:2], h)

    def has(self, digest: bytes) -> bool:
        with self._lock:
            if digest in self._mem:
                return True
        return os.path.exists(self._path(digest))

    def get(self, digest: bytes) -> bytes | None:
        with self._lock:
            data = self._mem.get(digest)
            if data is not None:
                self._mem.move_to_end(digest)
                return data
        try:
            with open(self._path(digest), "rb") as fh:
                data = fh.read()
        except OSError:
            return None
        self._remember(digest, data)
        return data

    def put(self, digest: bytes, data: bytes) -> None:
        path = self._path(digest)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        self._remember(digest, data)

    def _remember(self, digest: bytes, data: bytes) -> None:
        with self._lock:
            self._mem[digest] = data
            self._mem.move_to_end(digest)
            while len(self._mem) > self._mem_size:
                self._mem.popitem(last=False)

    def size(self) -> int:
        total = 0
        for root, _dirs, files in os.walk(self.dir):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total
