"""Тесты торрент-режима на локальной раздаче.

Сид — libtorrent (pip install libtorrent), наш клиент — homelib.bt. Без libtorrent
сетевые тесты пропускаются, разбор bencode/magnet/DHT проверяется всегда.
"""
import asyncio
import hashlib
import os
import random
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from homelib.bt import Metainfo, parse_magnet  # noqa: E402
from homelib.bt.bencode import decode, encode  # noqa: E402
from homelib.bt.dht import DHT  # noqa: E402
from homelib.db import Library  # noqa: E402
from homelib.torrents import TorrentManager  # noqa: E402
from tests.test_homelib import line, make_fb2  # noqa: E402

try:
    import libtorrent as lt
except ImportError:
    lt = None

PIECE = 64 * 1024


def build_library(root: str, version: int) -> None:
    """Раздача: папка lib/ с INPX и тремя (в v2 — четырьмя) архивами по ~3 МБ."""
    lib = os.path.join(root, "lib")
    os.makedirs(lib, exist_ok=True)
    rnd = random.Random(42)
    archives = 4 if version == 2 else 3
    inp_files = {}
    for a in range(archives):
        name = f"fb2-{a:03d}"
        with zipfile.ZipFile(os.path.join(lib, name + ".zip"), "w") as z:
            lines = ""
            for b in range(5):
                bid = f"{a}{b:02d}"
                # Фиксированные даты: неизменные архивы в новой версии раздачи побайтно те же.
                z.writestr(zipfile.ZipInfo(bid + ".fb2", (2020, 1, 1, 0, 0, 0)),
                           make_fb2(f"Книга {bid}", ("Автор", f"А{a}"), f"Аннотация {bid}"))
                # «Тяжёлые» соседи — несжимаемые данные, чтобы архив был большим.
                z.writestr(zipfile.ZipInfo(f"filler{b}.bin", (2020, 1, 1, 0, 0, 0)),
                           rnd.randbytes(600_000), zipfile.ZIP_STORED)
                lines += line(f"Автор,А{a},:", "sf:", f"Книга {bid}", "", "", bid, "1000", bid, "0",
                              "fb2", "2020-01-01", "ru", "", "")
            inp_files[name + ".inp"] = lines
    with zipfile.ZipFile(os.path.join(lib, "library.inpx"), "w") as z:
        z.writestr("collection.info", "Торрент-библиотека\nlib\n0\n")
        z.writestr("version.info", f"2024010{version}\n")
        for n, text in inp_files.items():
            z.writestr(n, text.encode())


def make_torrent(root: str, out: str, trackers=(), piece=PIECE) -> bytes:
    fs = lt.file_storage()
    lt.add_files(fs, os.path.join(root, "lib"))
    ct = lt.create_torrent(fs, piece, flags=lt.create_torrent.v1_only)
    for t in trackers:
        ct.add_tracker(t)
    lt.set_piece_hashes(ct, root)
    data = lt.bencode(ct.generate())
    with open(out, "wb") as fh:
        fh.write(data)
    return data


class Seeder:
    def __init__(self, root: str, torrent_path: str):
        self.ses = lt.session({
            "listen_interfaces": "127.0.0.1:0", "enable_dht": False, "enable_lsd": False,
            "enable_upnp": False, "enable_natpmp": False, "allow_multiple_connections_per_ip": True,
            "alert_mask": 0,
        })
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(torrent_path)
        params.save_path = root
        self.handle = self.ses.add_torrent(params)
        end = time.time() + 30
        while not self.handle.status().is_seeding and time.time() < end:
            time.sleep(0.1)
        assert self.handle.status().is_seeding, "сид не проверил файлы"
        self.port = self.ses.listen_port()

    def close(self):
        self.ses.pause()


def wait_ready(manager: TorrentManager, info_hash: str, timeout=60) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        st = next((s for s in manager.status() if s["info_hash"] == info_hash), {})
        if st.get("state") in ("ready", "error"):
            return st
        time.sleep(0.2)
    raise AssertionError(f"не дождались импорта: {manager.state.get(info_hash)}")


class ParsingTest(unittest.TestCase):
    def test_bencode_roundtrip(self):
        obj = {b"a": [1, b"x", {b"k": -5}], b"b": b"\x00\xff"}
        self.assertEqual(decode(encode(obj)), obj)

    def test_magnet(self):
        h = hashlib.sha1(b"x").hexdigest()
        m = parse_magnet(f"magnet:?xt=urn:btih:{h}&dn=Lib%20name&tr=udp%3A%2F%2Ft.example%3A80")
        self.assertEqual(m.hex, h)
        self.assertEqual(m.name, "Lib name")
        self.assertEqual(m.trackers, ["udp://t.example:80"])

    def test_dht_lookup_against_fake_node(self):
        """Наш DHT находит пиров у «узла», который отвечает values."""
        info_hash = os.urandom(20)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(5)
        port = sock.getsockname()[1]

        def node():
            data, addr = sock.recvfrom(4096)
            msg = decode(data)
            assert msg[b"q"] == b"get_peers" and msg[b"a"][b"info_hash"] == info_hash
            peer = socket.inet_aton("10.1.2.3") + (51413).to_bytes(2, "big")
            sock.sendto(encode({b"t": msg[b"t"], b"y": b"r",
                                b"r": {b"id": os.urandom(20), b"values": [peer], b"token": b"x"}}), addr)

        threading.Thread(target=node, daemon=True).start()
        found = []

        async def run():
            dht = DHT(bootstrap=[("127.0.0.1", port)])
            await dht.get_peers(info_hash, found.extend, max_queries=3)
            dht.transport.close()

        asyncio.run(run())
        sock.close()
        self.assertIn(("10.1.2.3", 51413), found)


@unittest.skipIf(lt is None, "нужен libtorrent для локальной раздачи")
class TorrentLibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "seed")
        build_library(self.src, 1)
        self.torrent = os.path.join(self.tmp, "lib.torrent")
        make_torrent(self.src, self.torrent)
        self.seeder = Seeder(self.src, self.torrent)
        self.lib = Library(os.path.join(self.tmp, "client.db"))

    def tearDown(self):
        self.seeder.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def manager(self, peers=True):
        return TorrentManager(self.lib, os.path.join(self.tmp, "cache"), use_dht=False,
                              extra_peers=[("127.0.0.1", self.seeder.port)] if peers else [])

    def read_book(self, m, coll_id, title):
        book = self.lib.books(coll_id, title=title)["items"][0]
        return book, m.read_book(book["collection_id"] and self.lib.collection(coll_id)["torrent_hash"],
                                 book["folder"], f"{book['file']}.fb2")

    def test_on_demand_reading(self):
        m = self.manager()
        h = m.add(self.torrent)
        st = wait_ready(m, h)
        self.assertEqual(st["state"], "ready", st)
        coll = self.lib.collections()[0]
        self.assertEqual(coll["book_count"], 15)
        self.assertEqual(coll["torrent_hash"], h)
        meta = m.meta(h)
        after_inpx = m.store.size()
        self.assertLess(after_inpx, meta.total_length * 0.1, "кроме INPX ничего не должно качаться")

        book = self.lib.books(coll["id"], title="Книга 102")["items"][0]
        self.assertFalse(m.is_cached(h, book["folder"], f"{book['file']}.fb2"))
        data = m.read_book(h, book["folder"], f"{book['file']}.fb2")
        with zipfile.ZipFile(os.path.join(self.src, "lib", book["folder"])) as z:
            self.assertEqual(data, z.read(f"{book['file']}.fb2"))
        self.assertTrue(m.is_cached(h, book["folder"], f"{book['file']}.fb2"))
        downloaded = m.store.size()
        archive_size = m.archive(h, book["folder"]).length
        # Оглавление архива + сама книга: несколько кусков по 64 КБ из архива ~3 МБ.
        self.assertLess(downloaded - after_inpx, archive_size * 0.25,
                        f"скачано {downloaded - after_inpx} из архива {archive_size}")

        # Через HTTP-слой сервера: карточка книги с описанием и чтение.
        from homelib import server
        info = server.read_book(self.lib, book)
        self.assertIn("Аннотация 102".encode(), info)

    def test_descriptions_without_whole_pieces(self):
        """Описание книги — блоками по 16 КБ, без загрузки кусков по 1 МБ."""
        big = os.path.join(self.tmp, "big.torrent")
        make_torrent(self.src, big, piece=1024 * 1024)
        seeder = Seeder(self.src, big)
        try:
            m = TorrentManager(self.lib, os.path.join(self.tmp, "cache2"), use_dht=False,
                               extra_peers=[("127.0.0.1", seeder.port)])
            h = m.add(big)
            self.assertEqual(wait_ready(m, h)["state"], "ready")
            coll = self.lib.collections()[0]
            s = m.session(h)
            stored = m.store.size()
            before = s.bytes_down
            book = self.lib.books(coll["id"], title="Книга 203")["items"][0]
            desc = m.book_description(book, h)
            self.assertIn("Аннотация 203", desc["annotation"])
            self.assertEqual(desc["publisher"], "Изд-во")
            self.assertLess(s.bytes_down - before, 200 * 1024, "описание не должно тянуть кусок целиком")
            self.assertEqual(m.store.size(), stored, "непроверенные блоки не попадают в кэш кусков")
            self.assertFalse(m.is_cached(h, book["folder"], f"{book['file']}.fb2"))
            # Сохранено в базе: второй раз — без сети.
            before = s.bytes_down
            self.assertEqual(m.book_description(book, h), desc)
            self.assertEqual(s.bytes_down, before)

            # Вся коллекция в фоне.
            m.describe_all(coll["id"])
            end = time.time() + 60
            while m.describe_status(coll["id"])["running"] and time.time() < end:
                time.sleep(0.2)
            st = m.describe_status(coll["id"])
            self.assertEqual((st["done"], st["total"]), (15, 15), st)
            self.assertLess(st["traffic"], 2 * 1024 * 1024, st)   # раздача ~9 МБ
            # Чтение книги после этого — как обычно, целыми проверенными кусками.
            data = m.read_book(h, book["folder"], f"{book['file']}.fb2")
            self.assertIn("Глава 1".encode(), data)
        finally:
            seeder.close()

    def test_magnet(self):
        m = self.manager()
        h = m.add(f"magnet:?xt=urn:btih:{Metainfo.from_torrent_bytes(open(self.torrent, 'rb').read()).hex}")
        st = wait_ready(m, h)
        self.assertEqual(st["state"], "ready", st)
        self.assertEqual(self.lib.collections()[0]["book_count"], 15)

    def test_trackers(self):
        port = self.seeder.port

        class Tracker(BaseHTTPRequestHandler):
            def do_GET(self):
                body = encode({b"interval": 60, b"peers": socket.inet_aton("127.0.0.1") + port.to_bytes(2, "big")})
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        http = ThreadingHTTPServer(("127.0.0.1", 0), Tracker)
        threading.Thread(target=http.serve_forever, daemon=True).start()

        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 0))

        def udp_tracker():
            udp.settimeout(30)
            try:
                while True:
                    data, addr = udp.recvfrom(2048)
                    action, tid = struct.unpack(">II", data[8:16])
                    if action == 0:
                        udp.sendto(struct.pack(">IIQ", 0, tid, 12345), addr)
                    else:
                        udp.sendto(struct.pack(">IIIII", 1, tid, 60, 0, 1)
                                   + socket.inet_aton("127.0.0.1") + port.to_bytes(2, "big"), addr)
            except OSError:
                pass

        threading.Thread(target=udp_tracker, daemon=True).start()
        from homelib.bt.tracker import announce
        ih = os.urandom(20)
        peers_http = asyncio.run(announce(f"http://127.0.0.1:{http.server_address[1]}/announce", ih, os.urandom(20), 1))
        peers_udp = asyncio.run(announce(f"udp://127.0.0.1:{udp.getsockname()[1]}/announce", ih, os.urandom(20), 1))
        self.assertEqual(peers_http, [("127.0.0.1", port)])
        self.assertEqual(peers_udp, [("127.0.0.1", port)])

        # Полный цикл: пир известен только из трекера.
        tpath = os.path.join(self.tmp, "tracked.torrent")
        make_torrent(self.src, tpath, [f"http://127.0.0.1:{http.server_address[1]}/announce"])
        m = self.manager(peers=False)
        st = wait_ready(m, m.add(tpath))
        self.assertEqual(st["state"], "ready", st)
        http.shutdown()
        udp.close()

    def test_update_keeps_favorites_and_cache(self):
        m = self.manager()
        h1 = m.add(self.torrent)
        wait_ready(m, h1)
        coll1 = self.lib.collections()[0]
        book = self.lib.books(coll1["id"], title="Книга 001")["items"][0]
        m.read_book(h1, book["folder"], f"{book['file']}.fb2")
        self.lib.set_favorite(book["id"], True)

        # Новая версия раздачи: добавился архив, обновился INPX.
        build_library(self.src, 2)
        t2 = os.path.join(self.tmp, "lib2.torrent")
        make_torrent(self.src, t2)
        seeder2 = Seeder(self.src, t2)
        try:
            m.extra_peers = [("127.0.0.1", seeder2.port)]
            h2 = m.add(t2)
            self.assertNotEqual(h1, h2)
            st = wait_ready(m, h2)
            self.assertEqual(st["state"], "ready", st)
            cols = self.lib.collections()
            self.assertEqual(len(cols), 1, "старая версия должна быть заменена")
            self.assertEqual(cols[0]["book_count"], 20)
            self.assertEqual([t["info_hash"] for t in m.status()], [h2])
            favs = self.lib.books(cols[0]["id"], favorites=True)["items"]
            self.assertEqual([b["title"] for b in favs], ["Книга 001"])
            # Первый архив не менялся, его куски совпадают — книга уже в кэше.
            self.assertTrue(m.is_cached(h2, book["folder"], f"{book['file']}.fb2"))
        finally:
            seeder2.close()


if __name__ == "__main__":
    unittest.main()
