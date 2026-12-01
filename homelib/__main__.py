"""HomeLib — домашняя библиотека для коллекций в формате INPX.

    python -m homelib serve                       # запустить веб-интерфейс
    python -m homelib import flibusta.inpx        # импортировать коллекцию
    python -m homelib list                        # список коллекций
    python -m homelib search "толстой война"      # поиск из консоли
    python -m homelib torrent add library.torrent # библиотека из торрента (книги по требованию)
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

    p = sub.add_parser("torrent", help="библиотеки из торрентов (книги по требованию)")
    tsub = p.add_subparsers(dest="tcmd", required=True)
    tp = tsub.add_parser("add", help="добавить .torrent или magnet-ссылку и импортировать INPX")
    tp.add_argument("source")
    tsub.add_parser("list", help="список торрентов")
    tp = tsub.add_parser("remove", help="удалить торрент и его коллекцию")
    tp.add_argument("info_hash")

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
    elif cmd == "torrent":
        from .torrents import TorrentManager
        tm = TorrentManager(lib, os.path.join(os.path.dirname(os.path.abspath(args.db)), "torrents"))
        if args.tcmd == "add":
            h = tm.add(args.source)
            last = ""
            while True:
                st = tm.state.get(h, {})
                s = tm.sessions.get(h)
                extra = f" (пиров: {s.stats()['peers']}, известно: {s.stats()['known']})" if s else ""
                line = (st.get("error") or st.get("message") or "") + extra
                if line != last:
                    print("\r" + line.ljust(90), end="", flush=True)
                    last = line
                if not st.get("busy"):
                    break
                time.sleep(0.5)
            print()
            return 1 if st.get("state") == "error" else 0
        if args.tcmd == "list":
            for t in tm.status():
                print(f"{t['info_hash']}  {t['name']}  — {', '.join(t['collections']) or 'нет коллекции'}")
        elif args.tcmd == "remove":
            tm.remove(args.info_hash)
            print("Удалено.")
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
