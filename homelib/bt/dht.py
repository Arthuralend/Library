"""Минимальный клиент DHT (BEP 5): поиск пиров по info_hash без трекеров."""
from __future__ import annotations

import asyncio
import os
import socket
from typing import Callable

from .bencode import BencodeError, decode, encode
from .tracker import Addr, parse_compact

BOOTSTRAP = [
    ("router.bittorrent.com", 6881),
    ("router.utorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("dht.libtorrent.org", 25401),
]


def _distance(a: bytes, b: bytes) -> int:
    return int.from_bytes(a, "big") ^ int.from_bytes(b, "big")


class DHT(asyncio.DatagramProtocol):
    def __init__(self, bootstrap: list[Addr] | None = None):
        self.node_id = os.urandom(20)
        self.bootstrap = list(BOOTSTRAP if bootstrap is None else bootstrap)
        self.transport = None
        self._pending: dict[bytes, asyncio.Future] = {}
        self._tid = 0
        self.good_nodes: dict[Addr, bytes] = {}   # узлы, которые нам отвечали

    async def start(self) -> None:
        if self.transport is None:
            loop = asyncio.get_running_loop()
            await loop.create_datagram_endpoint(lambda: self, local_addr=("0.0.0.0", 0))

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        try:
            msg = decode(data)
        except BencodeError:
            return
        if not isinstance(msg, dict):
            return
        y = msg.get(b"y")
        if y in (b"r", b"e"):
            fut = self._pending.pop(msg.get(b"t", b""), None)
            if fut and not fut.done():
                fut.set_result(msg)
        elif y == b"q":
            self._answer(msg, addr)

    def error_received(self, exc):
        pass

    def _answer(self, msg: dict, addr) -> None:
        """Вежливо отвечаем на ping / find_node / get_peers (без хранения анонсов)."""
        q = msg.get(b"q")
        r: dict = {b"id": self.node_id}
        if q in (b"find_node", b"get_peers"):
            nodes = b""
            for (ip, port), nid in list(self.good_nodes.items())[:8]:
                try:
                    nodes += nid + socket.inet_aton(ip) + port.to_bytes(2, "big")
                except OSError:
                    continue
            r[b"nodes"] = nodes
            if q == b"get_peers":
                r[b"token"] = os.urandom(4)
        elif q != b"ping":
            return
        self.transport.sendto(encode({b"t": msg.get(b"t", b""), b"y": b"r", b"r": r}), addr)

    async def _query(self, addr: Addr, q: bytes, args: dict, timeout: float = 3.0):
        self._tid = (self._tid + 1) % 65536
        tid = self._tid.to_bytes(2, "big")
        fut = asyncio.get_running_loop().create_future()
        self._pending[tid] = fut
        args = {**args, b"id": self.node_id}
        try:
            self.transport.sendto(encode({b"t": tid, b"y": b"q", b"q": q, b"a": args}), addr)
            msg = await asyncio.wait_for(fut, timeout)
        except (asyncio.TimeoutError, OSError):
            return None
        finally:
            self._pending.pop(tid, None)
        r = msg.get(b"r")
        if isinstance(r, dict) and isinstance(r.get(b"id"), bytes):
            self.good_nodes[addr] = r[b"id"]
            if len(self.good_nodes) > 500:
                self.good_nodes.pop(next(iter(self.good_nodes)))
        return r if isinstance(r, dict) else None

    async def _resolve_bootstrap(self) -> list[Addr]:
        loop = asyncio.get_running_loop()
        out = []
        for host, port in self.bootstrap:
            try:
                infos = await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_DGRAM)
                out += [(i[4][0], i[4][1]) for i in infos[:2]]
            except OSError:
                continue
        return out

    async def get_peers(self, info_hash: bytes, on_peers: Callable[[list[Addr]], None],
                        max_queries: int = 400, alpha: int = 8) -> int:
        """Итеративный поиск; найденные пиры отдаются в on_peers по мере появления."""
        await self.start()
        candidates: dict[Addr, bytes | None] = {a: None for a in await self._resolve_bootstrap()}
        candidates.update(dict(list(self.good_nodes.items())[-50:]))
        queried: set[Addr] = set()
        found = 0
        while len(queried) < max_queries:
            pending = [a for a in candidates if a not in queried]
            if not pending:
                break
            pending.sort(key=lambda a: _distance(candidates[a], info_hash) if candidates[a] else -1)
            batch = pending[:alpha]
            # Останавливаемся, когда ближе уже опрошенных 8 узлов ничего нет.
            done_ids = sorted(_distance(candidates[a], info_hash) for a in queried if candidates[a])
            if len(done_ids) >= 8 and candidates[batch[0]] and \
                    _distance(candidates[batch[0]], info_hash) > done_ids[7] and found:
                break
            queried.update(batch)
            results = await asyncio.gather(*(self._query(a, b"get_peers", {b"info_hash": info_hash})
                                              for a in batch))
            for r in results:
                if not r:
                    continue
                values = r.get(b"values")
                if isinstance(values, list):
                    peers = []
                    for v in values:
                        if isinstance(v, bytes):
                            peers += parse_compact(v)
                    if peers:
                        found += len(peers)
                        on_peers(peers)
                nodes = r.get(b"nodes")
                if isinstance(nodes, bytes):
                    for i in range(0, len(nodes) - 25, 26):
                        nid = nodes[i:i + 20]
                        ip = socket.inet_ntoa(nodes[i + 20:i + 24])
                        port = int.from_bytes(nodes[i + 24:i + 26], "big")
                        if port and (ip, port) not in candidates:
                            candidates[(ip, port)] = nid
        return found
