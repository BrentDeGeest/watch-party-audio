"""Draws app/ui/icon.ico (headphones on a dark rounded square). Needs only numpy."""
import os
import struct
import zlib

import numpy as np

S = 256
SS = 4  # supersampling for smooth edges
N = S * SS
y, x = np.mgrid[0:N, 0:N].astype(np.float32) / SS


def rounded_rect(x0, y0, x1, y1, r):
    cx = np.clip(x, x0 + r, x1 - r)
    cy = np.clip(y, y0 + r, y1 - r)
    return ((x - cx) ** 2 + (y - cy) ** 2) <= r * r


bg = rounded_rect(8, 8, 248, 248, 52)
c = 128
d = np.sqrt((x - c) ** 2 + (y - 132) ** 2)
band = (d >= 70) & (d <= 86) & (y <= 140)
cups = rounded_rect(48, 128, 92, 200, 18) | rounded_rect(164, 128, 208, 200, 18)
fg = band | cups

img = np.zeros((N, N, 4), np.float32)
img[bg] = (26, 29, 33, 255)
img[fg & bg] = (111, 181, 166, 255)
img = img.reshape(S, SS, S, SS, 4).mean(axis=(1, 3)).astype(np.uint8)

raw = b"".join(b"\x00" + img[r].tobytes() for r in range(S))


def chunk(t, data):
    return struct.pack(">I", len(data)) + t + data + struct.pack(">I", zlib.crc32(t + data) & 0xFFFFFFFF)


png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", S, S, 8, 6, 0, 0, 0))
       + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
ico = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22) + png

out = os.path.join(os.path.dirname(__file__), "..", "app", "ui", "icon.ico")
with open(out, "wb") as f:
    f.write(ico)
print("wrote", os.path.abspath(out))
