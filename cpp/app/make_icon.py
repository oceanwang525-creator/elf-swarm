"""Draws the icon of the program (a cell of a honeycomb) without any image library: elf.ico with six sizes.   python make_icon.py"""
import math
import struct
import zlib
from pathlib import Path


def inside(x, y, cx, cy, r, soft):
    """Distance to a hexagon with a corner on top and rounded corners; negative is inside."""
    x, y = abs(x - cx), abs(y - cy)
    r -= soft
    a = max(x - r * math.sqrt(3) / 2, x / 2 + y * math.sqrt(3) / 2 - r * math.sqrt(3) / 2)
    return a - soft * math.sqrt(3) / 2


def cover(d, px):
    return min(1.0, max(0.0, 0.5 - d / px))


def draw(n) -> bytes:
    px, rows = 1.0 / n, []
    cells = [(0.5, 0.5)] + [(0.5 + 0.272 * math.cos(math.radians(60 * k)), 0.5 + 0.272 * math.sin(math.radians(60 * k))) for k in range(6)]
    for j in range(n):
        row = bytearray(b"\0")
        for i in range(n):
            x, y = (i + 0.5) / n, (j + 0.5) / n
            a = cover(inside(x, y, 0.5, 0.5, 0.495, 0.10), px)
            top, low = (250, 190, 64), (226, 132, 22)
            c = [t + (l - t) * y for t, l in zip(top, low)]
            for k, (cx, cy) in enumerate(cells):
                if n < 32 and k:                                 # small sizes: only the cell in the middle
                    break
                m = cover(inside(x, y, cx, cy, 0.30 if n < 32 else 0.142, 0.03), px) * a
                ink, much = ((255, 250, 238), 0.96) if k == 0 else ((255, 226, 160), 0.62)
                c = [v + (q - v) * m * much for v, q in zip(c, ink)]
            row += bytes([*(int(v + 0.5) for v in c), int(a * 255 + 0.5)])
        rows.append(bytes(row))
    part = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0)) + part(b"IDAT", zlib.compress(b"".join(rows), 9)) + part(b"IEND", b"")


here = Path(__file__).resolve().parent
sizes = (16, 24, 32, 48, 64, 256)
pictures = [draw(n) for n in sizes]
at, head, body = 6 + 16 * len(sizes), struct.pack("<HHH", 0, 1, len(sizes)), b""
for n, p in zip(sizes, pictures):
    head += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(p), at + len(body))
    body += p
(here / "elf.ico").write_bytes(head + body)
print("elf.ico", len(head + body), "bytes")
