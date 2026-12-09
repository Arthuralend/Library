"""Иконка HomeLib из готовой картинки: прозрачные скруглённые углы, сетка macOS, .icns и favicon.

    pip install pillow
    python packaging/macos/icon_from_image.py картинка.png .

Создаёт packaging/macos/icon.png и HomeLib.icns, homelib/static/icon.png и apple-touch-icon.png.
"""
import io
import struct
import sys

from PIL import Image, ImageDraw

src, repo = sys.argv[1], sys.argv[2]
im = Image.open(src).convert("RGB")
w, h = im.size

# 1. Плитка: обрезаем 1% по краям (там чёрная кайма и обрез исходника) и кладём
#    ровную маску со скруглением как у иконок macOS (~22,4% стороны), со сглаживанием.
m = round(w * 0.012)
src_tile = im.crop((m, m, w - m, h - m))


def rounded_mask(size, ss=4):
    big = Image.new("L", (size * ss, size * ss), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, size * ss - 1, size * ss - 1),
                                          radius=round(size * ss * 0.2237), fill=255)
    return big.resize((size, size), Image.LANCZOS)


def tile_of(size):
    t = src_tile.resize((size, size), Image.LANCZOS).convert("RGBA")
    t.putalpha(rounded_mask(size))
    return t


tile = tile_of(1024)

# 2. Сетка macOS: плитка 824×824 по центру холста 1024×1024.
canvas = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
canvas.alpha_composite(tile_of(824), (100, 100))
canvas.save(f"{repo}/packaging/macos/icon.png", optimize=True)


def png(img, size):
    buf = io.BytesIO()
    img.resize((size, size), Image.LANCZOS).save(buf, "PNG", optimize=True)
    return buf.getvalue()


types = [(b"icp4", 16), (b"icp5", 32), (b"icp6", 64), (b"ic07", 128), (b"ic08", 256),
         (b"ic09", 512), (b"ic10", 1024), (b"ic11", 32), (b"ic12", 64), (b"ic13", 256), (b"ic14", 512)]
cache = {}
body = b""
for tag, size in types:
    data = cache.setdefault(size, png(canvas, size))
    body += tag + struct.pack(">I", len(data) + 8) + data
with open(f"{repo}/packaging/macos/HomeLib.icns", "wb") as fh:
    fh.write(b"icns" + struct.pack(">I", len(body) + 8) + body)

# 3. Для интерфейса: плитка без полей (вкладка браузера, заголовок программы).
tile_of(128).save(f"{repo}/homelib/static/icon.png", optimize=True)
tile_of(180).save(f"{repo}/homelib/static/apple-touch-icon.png", optimize=True)
print("ok")
