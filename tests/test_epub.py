"""Тесты конвертации FB2 → EPUB.

Если установлен epubcheck (pip install epubcheck, нужна Java), результат проверяется
официальным валидатором EPUB.
"""
import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from homelib import epub  # noqa: E402

PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")).decode()


def rich_fb2(encoding="utf-8") -> bytes:
    xml = f"""<?xml version="1.0" encoding="{encoding}"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
<description>
 <title-info>
  <genre>sf_social</genre><genre>prose_classic</genre>
  <author><first-name>Аркадий</first-name><middle-name>Натанович</middle-name><last-name>Стругацкий</last-name></author>
  <author><first-name>Борис</first-name><last-name>Стругацкий</last-name></author>
  <book-title>Пикник на обочине</book-title>
  <annotation><p>Знаменитая повесть о <emphasis>Зоне</emphasis>.</p><p>Второй абзац &amp; символы.</p></annotation>
  <date>1972</date>
  <coverpage><image l:href="#cover.jpg"/></coverpage>
  <lang>ru</lang>
  <translator><first-name>Иван</first-name><last-name>Переводчиков</last-name></translator>
  <sequence name="Мир Полудня" number="7"/>
 </title-info>
 <document-info><id>doc-123</id></document-info>
 <publish-info><publisher>Молодая гвардия</publisher><year>1980</year><isbn>978-5-17-000000-0</isbn></publish-info>
</description>
<body>
 <title><p>Пикник на обочине</p></title>
 <epigraph><p>Ты должен сделать добро из зла.</p><text-author>Р. П. Уоррен</text-author></epigraph>
 <section id="part1">
  <title><p>Часть первая</p><p>Рэдрик Шухарт</p></title>
  <p>Вступление к части.</p>
  <section id="ch1">
   <title><p>Глава 1</p></title>
   <p>Текст главы со сноской<a l:href="#n1" type="note">[1]</a> и ссылкой на <a l:href="#ch2">главу 2</a>.</p>
   <empty-line/>
   <image l:href="#pic.png"/>
   <poem><title><p>Стихи</p></title><stanza><v>Строка первая,</v><v>строка вторая.</v></stanza></poem>
   <table><tr><th>A</th><th>B</th></tr><tr><td colspan="2">ячейка</td></tr></table>
   <cite><p>Цитата</p><text-author>Автор цитаты</text-author></cite>
   <subtitle>* * *</subtitle>
   <p><strong>Жирный</strong>, <strikethrough>зачёркнутый</strikethrough>, H<sub>2</sub>O, x<sup>2</sup>, <code>code</code>.</p>
  </section>
  <section id="ch2">
   <title><p>Глава 2</p></title>
   <p>Вторая глава. &lt;script&gt;alert(1)&lt;/script&gt;</p>
  </section>
 </section>
 <section id="part2">
  <title><p>Часть вторая</p></title>
  <p>Короткая часть без подглав.</p>
 </section>
</body>
<body name="notes">
 <title><p>Примечания</p></title>
 <section id="n1"><title><p>1</p></title><p>Текст сноски.</p></section>
</body>
<binary id="cover.jpg" content-type="image/jpeg">{PNG}</binary>
<binary id="pic.png" content-type="image/png">{PNG}</binary>
</FictionBook>"""
    return xml.encode(encoding)


def messy_fb2() -> bytes:
    deep = "<p>Глубоко</p>"
    for i in range(6):
        deep = f'<section><title><p>Уровень {i}</p></title>{deep}</section>'
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
<description><title-info><book-title>Неряшливая книга</book-title><lang>xx-invalid-лат</lang>
<coverpage><image l:href="#missing.jpg"/></coverpage><date>около 1900 г.</date></title-info></description>
<body>
 <p>Текст прямо в body без разделов.</p>
 <section><p>Раздел без заголовка, ссылка на <a l:href="#нет-такого">пустоту</a>
   и <a l:href="file.fb2">локальный файл</a>, <unknown-tag>странный тег</unknown-tag>.</p>
   <image l:href="#broken.png"/></section>
 <section id="dup"><title><p>Дубли</p></title><p id="dup">Тот же id</p><p id="a b">id с пробелом</p>
   <a l:href="#a b">ссылка</a></section>
 {deep}
</body>
<binary id="broken.png" content-type="image/png">!!!не base64!!!</binary>
</FictionBook>"""
    return xml.encode()


def epubcheck_cmd():
    try:
        import epubcheck  # noqa: F401
    except ImportError:
        available = False
    else:
        available = bool(shutil.which("java"))
    if not available:
        if os.environ.get("HOMELIB_REQUIRE_EPUBCHECK"):
            raise RuntimeError("EPUBCheck обязателен (HOMELIB_REQUIRE_EPUBCHECK), но не найден")
        return None
    return [sys.executable, "-m", "epubcheck"]


class EpubTest(unittest.TestCase):
    def convert(self, data, fallback=None):
        out = epub.convert(data, fallback)
        z = zipfile.ZipFile(__import__("io").BytesIO(out))
        return out, z

    def test_structure(self):
        out, z = self.convert(rich_fb2())
        names = z.namelist()
        self.assertEqual(names[0], "mimetype")
        self.assertEqual(z.getinfo("mimetype").compress_type, zipfile.ZIP_STORED)
        self.assertEqual(z.read("mimetype"), b"application/epub+zip")
        for n in names:   # все XML-файлы корректны
            if n.endswith((".xhtml", ".opf", ".ncx", ".xml")):
                ET.fromstring(z.read(n))
        opf = z.read("OEBPS/content.opf").decode()
        self.assertIn("<dc:title>Пикник на обочине</dc:title>", opf)
        self.assertIn("Стругацкий Аркадий".replace("Стругацкий Аркадий", "Аркадий Натанович Стругацкий"), opf)
        self.assertIn('property="file-as">Стругацкий, Аркадий Натанович<', opf)
        self.assertIn("Мир Полудня", opf)
        self.assertIn('property="group-position">7<', opf)
        self.assertIn('name="calibre:series_index" content="7"', opf)
        self.assertIn("Иван Переводчиков", opf)
        self.assertIn("<dc:date>1980</dc:date>", opf)
        self.assertIn("Социально-психологическая фантастика", opf)
        self.assertIn('properties="cover-image"', opf)
        # тип картинки определяется по содержимому, а не по заявленному content-type
        self.assertIn('href="images/img001.png" media-type="image/png" properties="cover-image"', opf)

        # главы: часть 1 (вступление) + глава 1 + глава 2 + часть 2, плюс пролог с эпиграфом
        nav = z.read("OEBPS/nav.xhtml").decode()
        self.assertIn("Часть первая. Рэдрик Шухарт", nav)
        for title in ("Часть первая", "Глава 1", "Глава 2", "Часть вторая", "Примечания"):
            self.assertIn(title, nav)
        self.assertRegex(nav, r"Часть первая.*?<ol>.*?Глава 1", "главы вложены в часть")

        text = "".join(z.read(n).decode() for n in names if re.match(r"OEBPS/ch\d+\.xhtml", n))
        self.assertIn('epub:type="noteref"', text)
        self.assertIn('href="notes.xhtml#n1"', text)
        self.assertRegex(text, r'href="(ch\d+\.xhtml)?#ch2"')
        self.assertIn("&lt;script&gt;", text)
        self.assertNotIn("<script>", text)
        self.assertIn('<td colspan="2">', text)
        self.assertIn('src="images/', text)
        self.assertIn("<sub>2</sub>", text)
        notes = z.read("OEBPS/notes.xhtml").decode()
        self.assertIn('epub:type="footnote"', notes)
        self.assertIn('id="n1"', notes)

    def test_cp1251_and_fallback(self):
        data = rich_fb2("windows-1251")
        _, z = self.convert(data)
        self.assertIn("Пикник на обочине", z.read("OEBPS/content.opf").decode())
        # Книга без описания: название и автор берутся из каталога.
        bare = ('<?xml version="1.0" encoding="utf-8"?><FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
                "<description><title-info/></description><body><p>Просто текст.</p></body></FictionBook>").encode()
        _, z = self.convert(bare, {"title": "Из каталога", "authors": "Иванов Иван", "lang": "en",
                                   "series": "Цикл", "serno": 2})
        opf = z.read("OEBPS/content.opf").decode()
        self.assertIn("<dc:title>Из каталога</dc:title>", opf)
        self.assertIn("Иванов Иван", opf)
        self.assertIn("<dc:language>en</dc:language>", opf)
        self.assertIn('content="2"', opf)

    @unittest.skipIf(epubcheck_cmd() is None, "epubcheck не установлен")
    def test_epubcheck(self):
        tmp = tempfile.mkdtemp()
        try:
            for name, data in (("rich", rich_fb2()), ("cp1251", rich_fb2("windows-1251")),
                               ("messy", messy_fb2())):
                path = os.path.join(tmp, name + ".epub")
                with open(path, "wb") as fh:
                    fh.write(epub.convert(data))
                r = subprocess.run(epubcheck_cmd() + [path], capture_output=True, text=True, timeout=300)
                report = r.stdout + r.stderr
                self.assertEqual(r.returncode, 0, report)
                self.assertNotRegex(report, r"(ERROR|FATAL)\(", report)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
