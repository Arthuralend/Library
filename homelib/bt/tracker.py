"""Запросы к трекерам: HTTP(S) и UDP (BEP 3, BEP 15, BEP 23)."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import random
import struct
import urllib.request
from urllib.parse import quote_from_bytes, urlsplit

from .bencode import decode

Addr = tuple[str, int]


def parse_compact(data: bytes) -> list[Addr]:
    out = []
    for i in range(0, len(data) - 5, 6):
        ip = ".".join(str(b) for b in data[i:i + 4])
        port = int.from_bytes(data[i + 4:i + 6], "big")
        if port:
            out.append((ip, port))
    return out


def parse_compact6(data: bytes) -> list[Addr]:
    out = []
    for i in range(0, len(data) - 17, 18):
        ip = str(ipaddress.IPv6Address(data[i:i + 16]))
        port = int.from_bytes(data[i + 16:i + 18], "big")
        if port:
            out.append((ip, port))
    return out


async def announce(url: str, info_hash: bytes, peer_id: bytes, left: int,
                   port: int = 6881, timeout: float = 15) -> list[Addr]:
    scheme = urlsplit(url).scheme.lower()
    if scheme in ("http", "https"):
        return await asyncio.get_running_loop().run_in_executor(
            None, _http_announce, url, info_hash, peer_id, left, port, timeout)
    if scheme == "udp":
        return await asyncio.wait_for(_udp_announce(url, info_hash, peer_id, left, port), timeout)
    return []


def _http_announce(url, info_hash, peer_id, left, port, timeout) -> list[Addr]:
    sep = "&" if "?" in url else "?"
    full = (f"{url}{sep}info_hash={quote_from_bytes(info_hash)}&peer_id={quote_from_bytes(peer_id)}"
            f"&port={port}&uploaded=0&downloaded=0&left={left}&compact=1&numwant=200&event=started")
    req = urllib.request.Request(full, headers={"User-Agent": "HomeLib/0.2"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = decode(r.read(2_000_000))
    if not isinstance(resp, dict):
        return []
    if b"failure reason" in resp:
        raise RuntimeError(resp[b"failure reason"].decode("utf-8", "replace"))
    peers = resp.get(b"peers", b"")
    out: list[Addr] = []
    if isinstance(peers, bytes):
        out += parse_compact(peers)
    elif isinstance(peers, list):
        for p in peers:
            if isinstance(p, dict) and b"ip" in p:
                out.append((p[b"ip"].decode(), int(p[b"port"])))
    if isinstance(resp.get(b"peers6"), bytes):
        out += parse_compact6(resp[b"peers6"])
    return out


class _UDP(asyncio.DatagramProtocol):
    def __init__(self):
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.queue.put_nowait(data)

    def error_received(self, exc):
        pass


async def _udp_announce(url, info_hash, peer_id, left, port) -> list[Addr]:
    parts = urlsplit(url)
    host, uport = parts.hostname, parts.port or 80
    loop = asyncio.get_running_loop()
    transport, proto = await loop.create_datagram_endpoint(_UDP, remote_addr=(host, uport))
    try:
        async def call(packet: bytes, tid: int) -> bytes:
            for attempt in range(3):
                transport.sendto(packet)
                try:
                    while True:
                        data = await asyncio.wait_for(proto.queue.get(), 4 * (attempt + 1))
                        if len(data) >= 8 and struct.unpack(">I", data[4:8])[0] == tid:
                            return data
                except asyncio.TimeoutError:
                    continue
            raise asyncio.TimeoutError("UDP-трекер не отвечает")

        tid = random.getrandbits(32)
        data = await call(struct.pack(">QII", 0x41727101980, 0, tid), tid)
        action = struct.unpack(">I", data[:4])[0]
        if action != 0:
            raise RuntimeError(data[8:].decode("utf-8", "replace"))
        conn_id = struct.unpack(">Q", data[8:16])[0]
        tid = random.getrandbits(32)
        packet = struct.pack(">QII20s20sQQQIIIiH", conn_id, 1, tid, info_hash, peer_id,
                             0, left, 0, 2, 0, int.from_bytes(os.urandom(4), "big"), -1, port)
        data = await call(packet, tid)
        action = struct.unpack(">I", data[:4])[0]
        if action != 1:
            raise RuntimeError(data[8:].decode("utf-8", "replace"))
        return parse_compact(data[20:])
    finally:
        transport.close()
