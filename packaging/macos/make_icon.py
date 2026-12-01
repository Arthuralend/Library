"""Рисует иконку HomeLib (книжная полка) и сохраняет PNG и ICNS. Только стандартная библиотека.

    python make_icon.py <папка-назначения>
"""
from __future__ import annotations

import math
import os
import struct
import sys
import zlib

SIZE = 1024


def _sd_round_rect(px, py, cx, cy, hw, hh, r):
    qx = abs(px - cx) - hw + r
    qy = abs(py - cy) - hh + r
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - r


def _cov(d):  # сглаживание края шириной ~1px
    return max(0.0, min(1.0, 0.5 - d))


def _mix(a, b, t):
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


# (центр x, низ, полуширина, высота, цвет, наклон в радианах)
BOOKS = [
    (330, 735, 52, 400, (250, 246, 236), 0.0),
    (445, 735, 46, 450, (52, 50, 46), 0.0),
    (548, 735, 40, 360, (150, 172, 138), 0.0),
    (668, 735, 50, 420, (244, 205, 160), -0.22),
]


def render() -> list[list[tuple[int, int, int, int]]]:
    top, bottom = (226, 136, 104), (190, 92, 58)   # терракотовая палитра
    rows = []
    for y in range(SIZE):
        row = []
        py = y + 0.5
        bg = _mix(top, bottom, y / SIZE)
        for x in range(SIZE):
            px = x + 0.5
            a = _cov(_sd_round_rect(px, py, 512, 512, 412, 412, 185))
            if a <= 0:
                row.append((0, 0, 0, 0))
                continue
            col = bg
            # полка
            shelf = _cov(_sd_round_rect(px, py, 512, 760, 300, 24, 10))
            if shelf:
                col = _mix(col, (250, 249, 245), shelf)
            for bx, bb, hw, h, c, tilt in BOOKS:
                # поворот вокруг нижнего угла книги
                ox, oy = bx + hw, bb
                if tilt:
                    s, co = math.sin(-tilt), math.cos(-tilt)
                    dx, dy = px - ox, py - oy
                    qx, qy = ox + dx * co - dy * s, oy + dx * s + dy * co
                else:
                    qx, qy = px, py
                d = _sd_round_rect(qx, qy, bx, bb - h / 2, hw, h / 2, 10)
                k = _cov(d)
                if k:
                    shade = c
                    # полоски на корешке
                    rel = (bb - qy) / h
                    if 0.78 < rel < 0.82 or 0.18 < rel < 0.22:
                        shade = _mix(c, (60, 40, 30), 0.35)
                    col = _mix(col, shade, k)
            row.append((round(col[0]), round(col[1]), round(col[2]), round(a * 255)))
        rows.append(row)
    return rows


def downsample(img):
    out = []
    for y in range(0, len(img), 2):
        r1, r2 = img[y], img[y + 1]
        row = []
        for x in range(0, len(r1), 2):
            px = (r1[x], r1[x + 1], r2[x], r2[x + 1])
            a = sum(p[3] for p in px)
            if a == 0:
                row.append((0, 0, 0, 0))
                continue
            row.append(tuple(round(sum(p[i] * p[3] for p in px) / a) for i in range(3)) + (round(a / 4),))
        out.append(row)
    return out


def png_bytes(img) -> bytes:
    h, w = len(img), len(img[0])
    raw = b"".join(b"\x00" + bytes(v for p in row for v in p) for row in img)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def main(out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    img = render()
    pngs = {}
    size = SIZE
    while size >= 16:
        pngs[size] = png_bytes(img)
        if size > 16:
            img = downsample(img)
        size //= 2
    with open(os.path.join(out_dir, "HomeLib.png"), "wb") as fh:
        fh.write(pngs[1024])
    # ICNS из PNG-элементов (поддерживается macOS 10.7+)
    types = [(b"icp4", 16), (b"icp5", 32), (b"icp6", 64), (b"ic07", 128), (b"ic08", 256),
             (b"ic09", 512), (b"ic10", 1024), (b"ic11", 32), (b"ic12", 64), (b"ic13", 256),
             (b"ic14", 512)]
    body = b"".join(t + struct.pack(">I", len(pngs[s]) + 8) + pngs[s] for t, s in types)
    with open(os.path.join(out_dir, "HomeLib.icns"), "wb") as fh:
        fh.write(b"icns" + struct.pack(">I", len(body) + 8) + body)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ".")
