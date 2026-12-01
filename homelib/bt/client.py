"""Торрент-сессия «по требованию»: качаем только те куски, которые нужны прямо сейчас.

Поддерживается: BitTorrent v1 (BEP 3), расширения (BEP 10), загрузка метаданных по
magnet-ссылке (BEP 9), трекеры HTTP/UDP, DHT. Скачанные куски проверяются SHA1, хранятся
в PieceStore и раздаются другим участникам, пока соединение открыто.
"""
from __future__ import annotations

import asyncio
import hashlib
import math
import os
import random
import struct
import time
from typing import Callable

from .bencode import BencodeError, decode, decode_prefix, encode
from .dht import DHT
from .metainfo import Metainfo
from .store import PieceStore
from .tracker import Addr, announce

BLOCK = 16 * 1024
PIPELINE = 24
MAX_PEERS = 40
CONNECT_TIMEOUT = 8
REQUEST_TIMEOUT = 25
PROTOCOL = b"\x13BitTorrent protocol"
UT_METADATA = 3   # наш локальный id расширения ut_metadata

CHOKE, UNCHOKE, INTERESTED, NOT_INTERESTED, HAVE, BITFIELD, REQUEST, PIECE, CANCEL, PORT = range(10)
HAVE_ALL, HAVE_NONE, EXTENDED = 0x0E, 0x0F, 20


def make_peer_id() -> bytes:
    return b"-HL0200-" + os.urandom(12)


class TorrentError(Exception):
    pass


class PieceJob:
    """Загрузка куска: целиком (с проверкой SHA1) и/или отдельных блоков по 16 КБ.

    Отдельные блоки нужны, например, чтобы прочитать описание книги, не скачивая кусок
    на 4–16 МБ. Такие данные проверить по SHA1 нельзя — они используются только для показа.
    """

    def __init__(self, index: int, size: int, digest: bytes, loop):
        self.index = index
        self.size = size
        self.digest = digest
        self.offsets = list(range(0, size, BLOCK))
        self.blocks: dict[int, bytes] = {}
        self.requested: dict[int, dict["Peer", float]] = {}
        self.future: asyncio.Future = loop.create_future()
        self.full = False             # нужен ли кусок целиком
        self.waiters = 0
        self.partials: list[tuple[set[int], asyncio.Future]] = []
        self.failures = 0

    @property
    def received(self):
        return self.blocks.keys()

    def needed(self):
        if self.full:
            return self.offsets
        want: set[int] = set()
        for offsets, _ in self.partials:
            want |= offsets
        return sorted(want)

    def block_len(self, offset: int) -> int:
        return min(BLOCK, self.size - offset)

    def reset(self):
        self.blocks.clear()
        self.requested.clear()


class Peer:
    def __init__(self, session: "TorrentSession", addr: Addr):
        self.s = session
        self.addr = addr
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.connected = False
        self.peer_choking = True
        self.am_interested = False
        self.am_choking = True
        self.bitfield = bytearray()
        self.has_all = False
        self.outstanding: dict[tuple[int, int], float] = {}
        self.ext: dict[bytes, int] = {}
        self.metadata_size = 0
        self.last_recv = time.time()
        self.downloaded = 0

    # ----------------------------------------------------------------- utils
    def has(self, index: int) -> bool:
        if self.has_all:
            return True
        byte = index >> 3
        return byte < len(self.bitfield) and bool(self.bitfield[byte] & (0x80 >> (index & 7)))

    def _set_have(self, index: int) -> None:
        byte = index >> 3
        if byte >= len(self.bitfield):
            self.bitfield.extend(b"\0" * (byte + 1 - len(self.bitfield)))
        self.bitfield[byte] |= 0x80 >> (index & 7)

    def send(self, msg_id: int | None, payload: bytes = b"") -> None:
        if not self.writer or self.writer.is_closing():
            return
        if msg_id is None:
            self.writer.write(b"\0\0\0\0")
        else:
            self.writer.write(struct.pack(">IB", len(payload) + 1, msg_id) + payload)

    def send_ext(self, ext_id: int, payload: bytes) -> None:
        self.send(EXTENDED, bytes([ext_id]) + payload)

    def interested(self) -> None:
        if not self.am_interested:
            self.am_interested = True
            self.send(INTERESTED)

    def request(self, index: int, begin: int, length: int) -> None:
        self.outstanding[(index, begin)] = time.time()
        self.send(REQUEST, struct.pack(">III", index, begin, length))

    def close(self) -> None:
        if self.writer:
            try:
                self.writer.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ main
    async def run(self) -> None:
        try:
            self.reader, self.writer = await asyncio.wait_for(
                asyncio.open_connection(*self.addr), CONNECT_TIMEOUT)
            reserved = bytearray(8)
            reserved[5] |= 0x10      # расширения (BEP 10)
            reserved[7] |= 0x01      # DHT
            self.writer.write(PROTOCOL + bytes(reserved) + self.s.info_hash + self.s.peer_id)
            hs = await asyncio.wait_for(self.reader.readexactly(68), CONNECT_TIMEOUT)
            if hs[:20] != PROTOCOL or hs[28:48] != self.s.info_hash:
                raise TorrentError("чужой торрент")
            if hs[48:68] == self.s.peer_id:
                raise TorrentError("соединение с самим собой")
            self.connected = True
            if hs[25] & 0x10:
                hello = {b"m": {b"ut_metadata": UT_METADATA}, b"v": b"HomeLib", b"reqq": 250}
                if self.s.meta:
                    hello[b"metadata_size"] = len(self.s.meta.info_bytes)
                self.send_ext(0, encode(hello))
            self.s.on_connected(self)
            while True:
                header = await asyncio.wait_for(self.reader.readexactly(4), 200)
                length = struct.unpack(">I", header)[0]
                if length == 0:
                    self.last_recv = time.time()
                    continue
                if length > 2 * 1024 * 1024:
                    raise TorrentError("слишком большое сообщение")
                body = await asyncio.wait_for(self.reader.readexactly(length), 60)
                self.last_recv = time.time()
                self._handle(body[0], body[1:])
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, TorrentError,
                BencodeError, struct.error, ValueError):
            pass
        finally:
            self.connected = False
            self.close()
            self.s.on_disconnected(self)

    def _handle(self, msg_id: int, p: bytes) -> None:
        s = self.s
        if msg_id == CHOKE:
            self.peer_choking = True
            s.release_requests(self)
        elif msg_id == UNCHOKE:
            self.peer_choking = False
            s.pump(self)
        elif msg_id == INTERESTED:
            if self.am_choking and s.have_any():
                self.am_choking = False
                self.send(UNCHOKE)
        elif msg_id == NOT_INTERESTED:
            pass
        elif msg_id == HAVE:
            self._set_have(struct.unpack(">I", p[:4])[0])
            s.peer_updated(self)
        elif msg_id == BITFIELD:
            self.bitfield = bytearray(p)
            s.peer_updated(self)
        elif msg_id == HAVE_ALL:
            self.has_all = True
            s.peer_updated(self)
        elif msg_id == HAVE_NONE:
            self.bitfield = bytearray()
        elif msg_id == REQUEST:
            index, begin, length = struct.unpack(">III", p[:12])
            if not self.am_choking and length <= 128 * 1024:
                s.serve_block(self, index, begin, length)
        elif msg_id == PIECE:
            index, begin = struct.unpack(">II", p[:8])
            self.outstanding.pop((index, begin), None)
            self.downloaded += len(p) - 8
            s.on_block(self, index, begin, p[8:])
        elif msg_id == EXTENDED and p:
            self._handle_ext(p[0], p[1:])

    def _handle_ext(self, ext_id: int, p: bytes) -> None:
        if ext_id == 0:
            msg = decode(p)
            if isinstance(msg, dict):
                m = msg.get(b"m", {})
                if isinstance(m, dict):
                    self.ext = {k: v for k, v in m.items() if isinstance(v, int)}
                if isinstance(msg.get(b"metadata_size"), int):
                    self.metadata_size = msg[b"metadata_size"]
                self.s.peer_updated(self)
        elif ext_id == UT_METADATA:
            msg, end = decode_prefix(p)
            if isinstance(msg, dict):
                self.s.on_metadata_msg(self, msg, p[end:])


class TorrentSession:
    """Один торрент. Все методы, кроме *_sync, вызываются в потоке цикла asyncio."""

    def __init__(self, info_hash: bytes, store: PieceStore, meta: Metainfo | None = None,
                 trackers: list[str] | None = None, dht: DHT | None = None,
                 on_meta: Callable[[Metainfo], None] | None = None):
        self.info_hash = info_hash
        self.peer_id = make_peer_id()
        self.store = store
        self.meta = meta
        self.trackers = list(dict.fromkeys((trackers or []) + (meta.trackers if meta else [])))
        self.dht = dht
        self.on_meta = on_meta
        self.peers: dict[Addr, Peer] = {}
        self.known: dict[Addr, float] = {}    # адрес -> когда можно пробовать снова
        self.jobs: dict[int, PieceJob] = {}
        self.started = False
        self.loop: asyncio.AbstractEventLoop | None = None
        self.meta_future: asyncio.Future | None = None
        self._meta_parts: dict[int, bytes] = {}
        self._meta_peer: Peer | None = None
        self._have_cache: set[int] | None = None
        self.bytes_down = 0
        self._rate: list[tuple[float, int]] = []
        self.status = ""
        self.last_activity = time.time()

    # -------------------------------------------------------------- старт
    def start(self) -> None:
        self.last_activity = time.time()
        if self.started:
            return
        self.started = True
        self.loop = asyncio.get_running_loop()
        self.meta_future = self.loop.create_future()
        if self.meta:
            self.meta_future.set_result(self.meta)
        self._tasks = [self.loop.create_task(c) for c in
                       (self._connector(), self._tracker_loop(), self._dht_loop(), self._watchdog())]

    def stop(self) -> None:
        """Закрыть соединения и остановить фоновые задачи (вызывать в потоке цикла)."""
        for t in getattr(self, "_tasks", []):
            t.cancel()
        for peer in list(self.peers.values()):
            peer.close()
        for job in self.jobs.values():
            if not job.future.done():
                job.future.set_exception(TorrentError("торрент удалён"))
        self.jobs.clear()
        self.started = False

    def add_peers(self, addrs: list[Addr]) -> None:
        for a in addrs:
            self.known.setdefault(a, 0.0)

    async def _connector(self) -> None:
        while True:
            now = time.time()
            idle = not self.jobs and self.meta is not None and now - self.last_activity > 600
            if not idle and len(self.peers) < MAX_PEERS:
                ready = [a for a, t in self.known.items() if t <= now and a not in self.peers]
                random.shuffle(ready)
                for addr in ready[:MAX_PEERS - len(self.peers)]:
                    self.known[addr] = now + 300      # повторная попытка не раньше 5 минут
                    peer = Peer(self, addr)
                    self.peers[addr] = peer
                    self.loop.create_task(peer.run())
            await asyncio.sleep(1)

    async def _tracker_loop(self) -> None:
        while True:
            left = self.meta.total_length if self.meta else 1
            results = await asyncio.gather(
                *(announce(t, self.info_hash, self.peer_id, left) for t in self.trackers),
                return_exceptions=True)
            for r in results:
                if isinstance(r, list):
                    self.add_peers(r)
            await asyncio.sleep(900 if self.known else 120)

    async def _dht_loop(self) -> None:
        if not self.dht:
            return
        while True:
            try:
                await self.dht.get_peers(self.info_hash, self.add_peers)
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(600 if len(self.known) > 20 else 120)

    async def _watchdog(self) -> None:
        while True:
            await asyncio.sleep(2)
            now = time.time()
            for job in list(self.jobs.values()):
                for offset, holders in list(job.requested.items()):
                    for peer, t in list(holders.items()):
                        if now - t > REQUEST_TIMEOUT:
                            del holders[peer]
                            peer.outstanding.pop((job.index, offset), None)
                    if not holders:
                        del job.requested[offset]
            for peer in list(self.peers.values()):
                if peer.connected and now - peer.last_recv > 100:
                    peer.send(None)        # keep-alive
                self.pump(peer)
            self._rate = [(t, n) for t, n in self._rate if now - t < 10]

    # ---------------------------------------------------------- события пиров
    def on_connected(self, peer: Peer) -> None:
        self.known[peer.addr] = time.time() + 60
        if self.meta and self.have_any():
            peer.send(BITFIELD, self._bitfield())
        self.peer_updated(peer)

    def on_disconnected(self, peer: Peer) -> None:
        self.release_requests(peer)
        if self.peers.get(peer.addr) is peer:
            del self.peers[peer.addr]
        if self._meta_peer is peer:
            self._meta_peer = None
            self._request_metadata()

    def peer_updated(self, peer: Peer) -> None:
        if self.meta is None:
            self._request_metadata()
            return
        if any(peer.has(i) for i in self.jobs):
            peer.interested()
        self.pump(peer)

    def release_requests(self, peer: Peer) -> None:
        for (index, offset) in list(peer.outstanding):
            job = self.jobs.get(index)
            if job and offset in job.requested:
                job.requested[offset].pop(peer, None)
                if not job.requested[offset]:
                    del job.requested[offset]
        peer.outstanding.clear()

    # ------------------------------------------------------------ планировщик
    def pump(self, peer: Peer) -> None:
        if not peer.connected or peer.peer_choking or not self.jobs:
            return
        now = time.time()
        while len(peer.outstanding) < PIPELINE:
            picked = None
            for job in self.jobs.values():
                if not peer.has(job.index):
                    continue
                for off in job.needed():
                    if off not in job.blocks and off not in job.requested:
                        picked = (job, off)
                        break
                if picked:
                    break
            if not picked:   # «эндшпиль»: дублируем медленные запросы другим пирам
                for job in self.jobs.values():
                    if not peer.has(job.index):
                        continue
                    for off, holders in job.requested.items():
                        if off not in job.received and peer not in holders and len(holders) < 3 \
                                and min(holders.values()) < now - 4:
                            picked = (job, off)
                            break
                    if picked:
                        break
            if not picked:
                return
            job, off = picked
            job.requested.setdefault(off, {})[peer] = now
            peer.request(job.index, off, job.block_len(off))

    def on_block(self, peer: Peer, index: int, begin: int, data: bytes) -> None:
        job = self.jobs.get(index)
        self.bytes_down += len(data)
        self._rate.append((time.time(), len(data)))
        if job and begin not in job.blocks and begin % BLOCK == 0 and len(data) == job.block_len(begin):
            job.blocks[begin] = data
            for other in job.requested.pop(begin, {}):
                if other is not peer:
                    other.outstanding.pop((index, begin), None)
                    other.send(CANCEL, struct.pack(">III", index, begin, len(data)))
            for want, fut in list(job.partials):
                if want <= job.blocks.keys():
                    job.partials.remove((want, fut))
                    if not fut.done():
                        fut.set_result({o: job.blocks[o] for o in want})
            if job.full and len(job.blocks) == len(job.offsets):
                self._complete(job)
            elif not job.full and not job.partials:
                self._drop_job(job)
        self.pump(peer)

    def _drop_job(self, job: PieceJob) -> None:
        if self.jobs.get(job.index) is job:
            del self.jobs[job.index]
        for peer in self.peers.values():
            for off in list(job.requested):
                if (job.index, off) in peer.outstanding:
                    peer.outstanding.pop((job.index, off), None)
                    peer.send(CANCEL, struct.pack(">III", job.index, off, job.block_len(off)))

    def _complete(self, job: PieceJob) -> None:
        data = b"".join(job.blocks[o] for o in job.offsets)
        if hashlib.sha1(data).digest() != job.digest:
            job.failures += 1
            job.reset()
            if job.failures >= 5:
                del self.jobs[job.index]
                if not job.future.done():
                    job.future.set_exception(TorrentError("кусок не проходит проверку SHA1"))
            return
        self.store.put(job.digest, data)
        if self._have_cache is not None:
            self._have_cache.add(job.index)
        del self.jobs[job.index]
        if not job.future.done():
            job.future.set_result(data)
        for p in self.peers.values():
            if p.connected:
                p.send(HAVE, struct.pack(">I", job.index))

    # --------------------------------------------------------------- раздача
    def have_any(self) -> bool:
        return bool(self.meta) and bool(self._haves())

    def _haves(self) -> set[int]:
        if self._have_cache is None:
            self._have_cache = {i for i, h in enumerate(self.meta.piece_hashes) if self.store.has(h)}
        return self._have_cache

    def _bitfield(self) -> bytes:
        bf = bytearray(math.ceil(self.meta.num_pieces / 8))
        for i in self._haves():
            bf[i >> 3] |= 0x80 >> (i & 7)
        return bytes(bf)

    def serve_block(self, peer: Peer, index: int, begin: int, length: int) -> None:
        if not self.meta or index >= self.meta.num_pieces:
            return
        data = self.store.get(self.meta.piece_hashes[index])
        if data is not None and begin + length <= len(data):
            peer.send(PIECE, struct.pack(">II", index, begin) + data[begin:begin + length])

    # ------------------------------------------------------------ метаданные
    def _request_metadata(self) -> None:
        if self.meta or self._meta_peer:
            return
        for peer in self.peers.values():
            if peer.connected and peer.metadata_size and b"ut_metadata" in peer.ext:
                self._meta_peer = peer
                for i in range(math.ceil(peer.metadata_size / BLOCK)):
                    if i not in self._meta_parts:
                        peer.send_ext(peer.ext[b"ut_metadata"], encode({b"msg_type": 0, b"piece": i}))
                return

    def on_metadata_msg(self, peer: Peer, msg: dict, tail: bytes) -> None:
        if self.meta:
            if msg.get(b"msg_type") == 0 and b"ut_metadata" in peer.ext:   # отдаём свои метаданные
                i = msg.get(b"piece", 0)
                info = self.meta.info_bytes
                chunk = info[i * BLOCK:(i + 1) * BLOCK]
                peer.send_ext(peer.ext[b"ut_metadata"],
                              encode({b"msg_type": 1, b"piece": i, b"total_size": len(info)}) + chunk)
            return
        if msg.get(b"msg_type") == 2 and peer is self._meta_peer:   # отказ
            peer.metadata_size = 0
            self._meta_peer = None
            self._request_metadata()
            return
        if msg.get(b"msg_type") != 1 or not peer.metadata_size:
            return
        self._meta_parts[int(msg.get(b"piece", 0))] = tail
        total = math.ceil(peer.metadata_size / BLOCK)
        if len(self._meta_parts) >= total:
            info = b"".join(self._meta_parts[i] for i in range(total))[:peer.metadata_size]
            self._meta_parts.clear()
            self._meta_peer = None
            if hashlib.sha1(info).digest() != self.info_hash:
                peer.metadata_size = 0
                self._request_metadata()
                return
            self.meta = Metainfo(info, self.trackers)
            if self.on_meta:
                self.on_meta(self.meta)
            if not self.meta_future.done():
                self.meta_future.set_result(self.meta)
            for p in self.peers.values():
                self.peer_updated(p)

    # ------------------------------------------------------------ загрузка
    async def get_metadata(self, timeout: float) -> Metainfo:
        self.start()
        return await asyncio.wait_for(asyncio.shield(self.meta_future), timeout)

    async def fetch_piece(self, index: int, timeout: float) -> bytes:
        self.start()
        meta = self.meta
        digest = meta.piece_hashes[index]
        data = self.store.get(digest)
        if data is not None:
            return data
        job = self.jobs.get(index)
        if job is None:
            job = PieceJob(index, meta.piece_size(index), digest, self.loop)
            self.jobs[index] = job
        job.full = True
        job.waiters += 1
        self._kick(index)
        try:
            return await asyncio.wait_for(asyncio.shield(job.future), timeout)
        except asyncio.TimeoutError:
            job.waiters -= 1
            if job.waiters <= 0 and self.jobs.get(index) is job:
                job.full = False
                if not job.partials:
                    self._drop_job(job)
            raise TorrentError(self.explain()) from None

    def _kick(self, index: int) -> None:
        for peer in list(self.peers.values()):
            if peer.has(index):
                peer.interested()
                self.pump(peer)

    async def fetch_blocks(self, index: int, begin: int, length: int, timeout: float) -> bytes:
        """Байты [begin, begin+length) куска index — без загрузки всего куска.

        Если кусок уже скачан, берётся из кэша (проверенные данные); иначе запрашиваются
        только нужные блоки по 16 КБ (непроверенные данные — только для показа).
        """
        self.start()
        meta = self.meta
        data = self.store.get(meta.piece_hashes[index])
        if data is not None:
            return data[begin:begin + length]
        size = meta.piece_size(index)
        want = set(range(begin - begin % BLOCK, min(begin + length, size), BLOCK))
        job = self.jobs.get(index)
        if job is None:
            job = PieceJob(index, size, meta.piece_hashes[index], self.loop)
            self.jobs[index] = job
        if want <= job.blocks.keys():
            blocks = {o: job.blocks[o] for o in want}
        else:
            fut = self.loop.create_future()
            job.partials.append((want, fut))
            self._kick(index)
            try:
                blocks = await asyncio.wait_for(asyncio.shield(fut), timeout)
            except asyncio.TimeoutError:
                if (want, fut) in job.partials:
                    job.partials.remove((want, fut))
                if not job.full and not job.partials:
                    self._drop_job(job)
                raise TorrentError(self.explain()) from None
        raw = b"".join(blocks[o] for o in sorted(blocks))
        first = min(blocks)
        return raw[begin - first:begin - first + length]

    def explain(self) -> str:
        connected = sum(1 for p in self.peers.values() if p.connected)
        if not self.known:
            return "не найдено ни одного участника раздачи (трекеры и DHT молчат)"
        if not connected:
            return f"найдено участников: {len(self.known)}, но ни один не принял соединение"
        return f"участники раздачи ({connected}) не отдали нужную часть вовремя"

    def stats(self) -> dict:
        now = time.time()
        recent = sum(n for t, n in self._rate if now - t < 5)
        return {
            "peers": sum(1 for p in self.peers.values() if p.connected),
            "known": len(self.known),
            "rate": recent // 5,
            "downloaded": self.bytes_down,
            "active": len(self.jobs),
        }
