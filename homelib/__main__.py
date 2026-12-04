"""HomeLib — домашняя библиотека для коллекций в формате INPX.

    python -m homelib serve                       # запустить веб-интерфейс
    python -m homelib import flibusta.inpx        # импортировать коллекцию
    python -m homelib list                        # список коллекций
    python -m homelib search "толстой война"      # поиск из консоли
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import webbrowser

from .db import Library

DEFAULT_DB = os.path.join(os.path.expanduser("~"), ".homelib", "library.db")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(prog="homelib", description="Домашняя библиотека (INPX)")
    parser.add_argument("--db", default=os.environ.get("HOMELIB_DB", DEFAULT_DB),
                        help=f"файл базы данных (по умолчанию {DEFAULT_DB})")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("serve", help="запустить веб-интерфейс и OPDS")
    p.add_argument("--host", default="127.0.0.1",
                   help="адрес (0.0.0.0 — доступ из локальной сети, например для читалки)")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--no-browser", action="store_true", help="не открывать браузер")
    p.add_argument("--allow-remote-admin", action="store_true",
                   help="разрешить импорт/удаление/избранное не только с этого компьютера")

    p = sub.add_parser("import", help="импортировать INPX")
    p.add_argument("inpx")
    p.add_argument("--lib-dir", help="папка с zip-архивами книг (по умолчанию — рядом с INPX)")

    sub.add_parser("list", help="список коллекций")

    p = sub.add_parser("remove", help="удалить коллекцию из базы")
    p.add_argument("id", type=int)

    p = sub.add_parser("convert", help="сконвертировать FB2 в EPUB")
    p.add_argument("source", help="файл .fb2 (или .fb2.zip) либо номер книги в библиотеке (--book)")
    p.add_argument("-o", "--output", help="куда сохранить .epub (по умолчанию — рядом)")
    p.add_argument("--book", action="store_true", help="source — id книги в библиотеке")

    p = sub.add_parser("search", help="поиск книг")
    p.add_argument("query")
    p.add_argument("--collection", type=int)
    p.add_argument("--limit", type=int, default=30)

    args = parser.parse_args(argv)
    os.makedirs(os.path.dirname(os.path.abspath(args.db)), exist_ok=True)
    cmd = args.cmd or "serve"

    if cmd == "serve":
        from .server import serve
        host = getattr(args, "host", "127.0.0.1")
        port = getattr(args, "port", 8080)
        if not getattr(args, "no_browser", False):
            import threading
            threading.Timer(1.0, webbrowser.open, (f"http://localhost:{port}/",)).start()
        serve(args.db, host, port, getattr(args, "allow_remote_admin", False))
        return 0

    lib = Library(args.db)
    if cmd == "import":
        start = time.time()

        def progress(n):
            print(f"\r  импортировано книг: {n}", end="", flush=True)

        coll_id = lib.import_inpx(args.inpx, args.lib_dir, progress)
        coll = lib.collection(coll_id)
        print(f"\nГотово за {time.time() - start:.1f} с: «{coll['name']}» (id={coll_id}),"
              f" книг: {coll['book_count']}, папка книг: {coll['lib_dir']}")
    elif cmd == "list":
        cols = lib.collections()
        if not cols:
            print("Коллекций нет. Импортируйте INPX: python -m homelib import файл.inpx")
        for c in cols:
            print(f"[{c['id']}] {c['name']} — {c['book_count']} книг, версия {c['version'] or '-'}\n"
                  f"     INPX: {c['inpx_path']}\n     Книги: {c['lib_dir']}")
    elif cmd == "remove":
        lib.delete_collection(args.id)
        print("Удалено.")
    elif cmd == "convert":
        from . import epub
        from .server import book_filename, read_book
        if args.book:
            book = lib.book(int(args.source))
            if not book:
                print("Книга не найдена")
                return 1
            data, fallback = read_book(lib, book), book
            out = args.output or book_filename(book) + ".epub"
        else:
            with open(args.source, "rb") as fh:
                data = fh.read()
            if data[:2] == b"PK":   # .fb2.zip
                import io
                import zipfile
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    name = next(n for n in zf.namelist() if n.lower().endswith(".fb2"))
                    data = zf.read(name)
            fallback = None
            base = args.source[:-4] if args.source.lower().endswith(".zip") else args.source
            out = args.output or os.path.splitext(base)[0] + ".epub"
        with open(out, "wb") as fh:
            fh.write(epub.convert(data, fallback))
        print(f"Готово: {out}")
    elif cmd == "search":
        cols = lib.collections()
        if not cols:
            print("Коллекций нет.")
            return 1
        coll_id = args.collection or cols[0]["id"]
        res = lib.books(coll_id, query=args.query, limit=args.limit, sort="authors")
        for b in res["items"]:
            series = f" [{b['series']}{' #' + str(b['serno']) if b['serno'] else ''}]" if b["series"] else ""
            print(f"{b['id']:>8}  {b['authors']} — {b['title']}{series} ({b['ext']}, {b['lang']})")
        print(f"Найдено: {res['total']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
