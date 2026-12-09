import base64
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from homelib import fb2  # noqa: E402
from homelib.db import Library  # noqa: E402
from homelib.inpx import InpxFile, parse_authors  # noqa: E402
from homelib.server import ImportState, make_handler  # noqa: E402

PNG = base64.b64encode(
    bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                  "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
).decode()


def make_fb2(title, author, annotation="", cover=False, encoding="utf-8"):
    cover_xml = '<coverpage><image l:href="#cover.png"/></coverpage>' if cover else ""
    binary = f'<binary id="cover.png" content-type="image/png">{PNG}</binary>' if cover else ""
    last, first = author
    xml = f"""<?xml version="1.0" encoding="{encoding}"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
<description><title-info><genre>sf</genre>
<author><first-name>{first}</first-name><last-name>{last}</last-name></author>
<book-title>{title}</book-title><annotation><p>{annotation}</p></annotation>{cover_xml}<lang>ru</lang>
</title-info><publish-info><publisher>Изд-во</publisher><year>1999</year></publish-info></description>
<body><title><p>{title}</p></title><section><title><p>Глава 1</p></title>
<p>Текст <emphasis>книги</emphasis> &amp; сноска<a l:href="#n1" type="note">1</a>.</p>
<p>&lt;script&gt;alert(1)&lt;/script&gt;</p></section></body>
<body name="notes"><section id="n1"><p>Примечание</p></section></body>
{binary}</FictionBook>"""
    return xml.encode(encoding)


def line(*fields):
    return "\x04".join(fields) + "\x04\r\n"


class LibraryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        lib_dir = os.path.join(cls.tmp, "lib")
        os.makedirs(lib_dir)
        books1 = [
            ("100", make_fb2("Война и мир", ("Толстой", "Лев"), "Роман-эпопея", cover=True)),
            ("101", make_fb2("Анна Каренина", ("Толстой", "Лев"), "Роман", encoding="windows-1251")),
        ]
        with zipfile.ZipFile(os.path.join(lib_dir, "fb2-000100-000101.zip"), "w") as z:
            for name, data in books1:
                z.writestr(name + ".fb2", data)
        with zipfile.ZipFile(os.path.join(lib_dir, "fb2-000200-000201.zip"), "w") as z:
            z.writestr("200.fb2", make_fb2("Пикник на обочине", ("Стругацкий", "Аркадий")))
        inp1 = (
            line("Толстой,Лев,Николаевич:", "prose_rus_classic:", "Война и мир", "", "", "100",
                 "1000", "100", "0", "fb2", "2009-01-01", "ru", "5", "")
            + line("Толстой,Лев,Николаевич:", "prose_rus_classic:love_history:", "Анна Каренина",
                   "", "", "101", "900", "101", "0", "fb2", "2010-01-01", "ru", "4", "")
        )
        inp2 = (
            line("Стругацкий,Аркадий,Натанович:Стругацкий,Борис,Натанович:", "sf_social:",
                 "Пикник на обочине", "Мир Полудня", "7", "200", "500", "200", "0", "fb2",
                 "2011-05-05", "ru", "5", "сталкер")
            + line("Ёжиков,Иван,:", "sf:", "Удалённая книга", "", "", "201", "10", "201", "1",
                   "fb2", "2012-01-01", "ru", "", "")
            + line("Smith,John,:", "sf_space:", "Star Way", "Space Saga", "2", "202", "10", "202",
                   "0", "epub", "2013-01-01", "en", "", "")
        )
        cls.inpx = os.path.join(lib_dir, "test.inpx")
        with zipfile.ZipFile(cls.inpx, "w") as z:
            z.writestr("collection.info", "Тестовая библиотека\ntest\n65536\nОписание\n")
            z.writestr("version.info", "20240101\n")
            z.writestr("fb2-000100-000101.inp", inp1.encode("utf-8"))
            z.writestr("fb2-000200-000201.inp", inp2.encode("utf-8"))
        cls.lib = Library(os.path.join(cls.tmp, "lib.db"))
        cls.coll = cls.lib.import_inpx(cls.inpx)

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.lib, ImportState(), False))
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}") as r:
            return r.status, r.headers, r.read()

    def get_json(self, path):
        return json.loads(self.get(path)[2])

    # ----------------------------------------------------------------- parsing
    def test_parse_authors(self):
        a = parse_authors("Стругацкий,Аркадий,Натанович:Стругацкий,Борис,Натанович:")
        self.assertEqual([x.full_name for x in a],
                         ["Стругацкий Аркадий Натанович", "Стругацкий Борис Натанович"])

    def test_collection_info(self):
        with InpxFile(self.inpx) as f:
            self.assertEqual(f.info.name, "Тестовая библиотека")
            self.assertEqual(f.info.version, "20240101")
        c = self.lib.collection(self.coll)
        self.assertEqual(c["book_count"], 5)

    def test_reimport_replaces(self):
        coll = self.lib.import_inpx(self.inpx)
        self.assertEqual(len(self.lib.collections()), 1)
        type(self).coll = coll

    # ----------------------------------------------------------------- queries
    def test_authors_and_letters(self):
        letters = [l["letter"] for l in self.lib.letters(self.coll, "authors")]
        self.assertEqual(letters, ["С", "Т", "S"])  # Ёжиков — только удалённая книга
        res = self.lib.authors(self.coll, letter="С")
        self.assertEqual(res["total"], 2)
        res = self.lib.authors(self.coll, query="толст")
        self.assertEqual(res["items"][0]["book_count"], 2)

    def test_search(self):
        self.assertEqual(self.lib.books(self.coll, query="пикник")["total"], 1)
        self.assertEqual(self.lib.books(self.coll, query="стругацк обоч")["total"], 1)
        self.assertEqual(self.lib.books(self.coll, query="ежиков")["total"], 0)
        self.assertEqual(self.lib.books(self.coll, query="ежиков", show_deleted=True)["total"], 1)
        self.assertEqual(self.lib.books(self.coll, title="КАРЕНИНА")["total"], 1)
        self.assertEqual(self.lib.books(self.coll, lang="en")["total"], 1)

    def test_genres_and_series(self):
        groups = {g["group"] for g in self.lib.genres(self.coll)}
        self.assertIn("Фантастика", groups)
        self.assertIn("Проза", groups)
        self.assertEqual(self.lib.books(self.coll, genre="love_history")["total"], 1)
        series = self.lib.series(self.coll)["items"]
        self.assertEqual({s["name"] for s in series}, {"Мир Полудня", "Space Saga"})

    def test_favorites(self):
        book = self.lib.books(self.coll, query="мир")["items"][0]
        self.lib.set_favorite(book["id"], True)
        self.assertEqual(self.lib.books(self.coll, favorites=True)["total"], 1)
        self.lib.set_favorite(book["id"], False)
        self.assertEqual(self.lib.books(self.coll, favorites=True)["total"], 0)

    # --------------------------------------------------------------------- fb2
    def test_fb2_description_cp1251(self):
        info = fb2.description(make_fb2("Тест", ("Иванов", "Иван"), "Аннотация", True, "windows-1251"))
        self.assertIn("Аннотация", info["annotation"])
        self.assertEqual(info["publisher"], "Изд-во")
        self.assertTrue(info["cover"])

    def test_fb2_html_escapes(self):
        out = fb2.to_html(make_fb2("Тест", ("Иванов", "Иван")))
        self.assertIn("<em>книги</em>", out["html"])
        self.assertIn("&lt;script&gt;", out["html"])
        self.assertNotIn("<script>", out["html"])
        self.assertIn('href="#n1"', out["html"])

    # -------------------------------------------------------------------- http
    def test_http_api(self):
        status, _, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"HomeLib", body)
        cols = self.get_json("/api/collections")
        cid = cols[0]["id"]
        books = self.get_json(f"/api/c/{cid}/books?q=" + urllib.request.quote("война"))
        bid = books["items"][0]["id"]
        info = self.get_json(f"/api/books/{bid}")
        self.assertTrue(info["available"])
        self.assertTrue(info["has_cover"])
        self.assertIn("Роман-эпопея", info["annotation"])
        status, headers, data = self.get(f"/api/books/{bid}/cover")
        self.assertEqual(headers["Content-Type"], "image/png")
        status, headers, data = self.get(f"/api/books/{bid}/download")
        self.assertIn("filename*=UTF-8''", headers["Content-Disposition"])
        self.assertTrue(data.startswith(b"<?xml"))
        status, headers, data = self.get(f"/api/books/{bid}/download?fmt=zip")
        self.assertEqual(headers["Content-Type"], "application/zip")
        status, headers, data = self.get(f"/api/books/{bid}/download?fmt=epub")
        self.assertEqual(headers["Content-Type"], "application/epub+zip")
        self.assertIn(".epub", headers["Content-Disposition"])
        with zipfile.ZipFile(__import__("io").BytesIO(data)) as z:
            self.assertEqual(z.read("mimetype"), b"application/epub+zip")
            self.assertIn("Война и мир", z.read("OEBPS/content.opf").decode())
        status, _, page = self.get(f"/api/books/{bid}/read")
        self.assertIn("Глава 1".encode(), page)
        self.assertIn(b'id="jumpbar"', page)          # панель «Назад / Закрыть» для сносок
        self.assertIn('href="#n1"'.encode(), page)
        # книга в cp1251
        bid2 = self.get_json(f"/api/c/{cid}/books?q=" + urllib.request.quote("каренина"))["items"][0]["id"]
        self.assertIn("Роман", self.get_json(f"/api/books/{bid2}")["annotation"])

    def test_missing_archive(self):
        cid = self.get_json("/api/collections")[0]["id"]
        bid = self.get_json(f"/api/c/{cid}/books?lang=en")["items"][0]["id"]
        self.assertFalse(self.get_json(f"/api/books/{bid}")["available"])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get(f"/api/books/{bid}/download")
        self.assertEqual(ctx.exception.code, 404)

    def test_static_traversal(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.get("/../db.py")
        with self.assertRaises(urllib.error.HTTPError):
            self.get("/%2e%2e/db.py")

    def test_opds(self):
        import xml.etree.ElementTree as ET
        for path in ["/opds", "/opds/opensearch.xml"]:
            ET.fromstring(self.get(path)[2])
        cid = self.get_json("/api/collections")[0]["id"]
        for path in [f"/opds/c/{cid}/authors", f"/opds/c/{cid}/authors?letter=%D0%A1",
                     f"/opds/c/{cid}/genres", f"/opds/c/{cid}/genres/g0", f"/opds/c/{cid}/new",
                     f"/opds/c/{cid}/series?letter=%D0%9C", "/opds/search?q=%D0%BC%D0%B8%D1%80"]:
            root = ET.fromstring(self.get(path)[2])
            self.assertTrue(root.findall("{http://www.w3.org/2005/Atom}entry"), path)
        feed = self.get(f"/opds/c/{cid}/new")[2].decode()
        self.assertIn('type="application/epub+zip"', feed)


class NewsTest(unittest.TestCase):
    """Раздел «Новинки»: книги из новых архивов после обновления коллекции."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.inpx = os.path.join(self.tmp, "lib.inpx")
        self.lib = Library(os.path.join(self.tmp, "lib.db"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_inpx(self, archives: int):
        """Архив a содержит книги a01..a03; INPX описывает первые archives архивов."""
        with zipfile.ZipFile(self.inpx, "w") as z:
            z.writestr("collection.info", "Новинки\nnews\n0\n")
            for a in range(1, archives + 1):
                z.writestr(f"fb2-{a:03d}.inp", "".join(
                    line(f"Автор{a},Имя,:", "sf:", f"Книга {a}-{b}", "", "", f"{a}0{b}", "100",
                         f"{a}0{b}", "0", "fb2", "2024-01-01", "ru", "", "") for b in range(1, 4)).encode())

    def test_news_lifecycle(self):
        self.write_inpx(2)
        cid = self.lib.import_inpx(self.inpx)
        self.assertEqual(self.lib.news(cid)["count"], 0, "первый импорт — без новинок")

        fav = self.lib.books(cid, title="Книга 1-1")["items"][0]
        self.lib.set_favorite(fav["id"], True)

        self.write_inpx(3)                    # добавился архив fb2-003
        cid = self.lib.import_inpx(self.inpx)
        news = self.lib.news(cid)
        self.assertEqual(news["count"], 3)
        self.assertTrue(news["since"])
        self.assertEqual([g["code"] for g in news["genres"]], ["sf"])
        titles = sorted(b["title"] for b in self.lib.books(cid, new=True)["items"])
        self.assertEqual(titles, ["Книга 3-1", "Книга 3-2", "Книга 3-3"])
        self.assertTrue(all(b["is_new"] for b in self.lib.books(cid, new=True)["items"]))
        self.assertEqual(self.lib.books(cid, favorites=True)["total"], 1, "избранное сохраняется")

        # не закрыли раздел — пришло ещё обновление: новинки копятся
        self.write_inpx(4)
        cid = self.lib.import_inpx(self.inpx)
        self.assertEqual(self.lib.news(cid)["count"], 6)

        # обновление без изменений новинок не добавляет и не теряет
        cid = self.lib.import_inpx(self.inpx)
        self.assertEqual(self.lib.news(cid)["count"], 6)

        self.lib.dismiss_news(cid)
        self.assertEqual(self.lib.news(cid), {"count": 0, "since": None, "genres": []})
        cid = self.lib.import_inpx(self.inpx)
        self.assertEqual(self.lib.news(cid)["count"], 0, "после закрытия старые новинки не возвращаются")

    def test_news_http(self):
        self.write_inpx(1)
        self.lib.import_inpx(self.inpx)
        self.write_inpx(2)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.lib, ImportState(), False))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(path, method="GET"):
            req = urllib.request.Request(base + path, method=method, data=b"" if method != "GET" else None)
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read())

        try:
            cid = call("/api/collections")[0]["id"]
            call(f"/api/collections/{cid}/reimport", "POST")      # «↻ Обновить»
            for _ in range(100):
                st = call("/api/import-status")
                if not st["running"]:
                    break
                time.sleep(0.05)
            self.assertEqual(st["news"], 3, st)
            self.assertIn("новинок: 3", st["message"])
            cid = call("/api/collections")[0]["id"]
            self.assertEqual(call(f"/api/c/{cid}/news")["count"], 3)
            self.assertEqual(call(f"/api/c/{cid}/books?new=1")["total"], 3)
            self.assertEqual(call(f"/api/c/{cid}/news", "DELETE")["count"], 0)
            self.assertEqual(call(f"/api/c/{cid}/books?new=1")["total"], 0)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
