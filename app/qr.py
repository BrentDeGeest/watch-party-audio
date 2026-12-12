"""A small QR code maker (no extra library): text up to 78 characters -> SVG.
Fixed size: version 4 (33x33), error correction L, byte mode."""

N = 33
DATA, ECC = 80, 20  # codewords


def _gf():
    exp, log, x = [0] * 512, [0] * 256, 1
    for i in range(255):
        exp[i], log[x] = x, i
        x = (x << 1) ^ (0x11D if x & 0x80 else 0)
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


EXP, LOG = _gf()


def _ecc(data):
    gen = [1]
    for i in range(ECC):
        nxt = gen + [0]
        for j, g in enumerate(gen):
            if g:
                nxt[j + 1] ^= EXP[LOG[g] + i]
        gen = nxt
    rem = list(data) + [0] * ECC
    for i in range(len(data)):
        f = rem[i]
        if f:
            for j, g in enumerate(gen):
                if g:
                    rem[i + j] ^= EXP[LOG[g] + LOG[f]]
    return rem[-ECC:]


MASKS = [lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0,
         lambda r, c: (r + c) % 3 == 0, lambda r, c: (r // 2 + c // 3) % 2 == 0,
         lambda r, c: (r * c) % 2 + (r * c) % 3 == 0, lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
         lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0]


def _penalty(m):
    p = 0
    for lines in (m, [list(x) for x in zip(*m)]):
        for row in lines:
            run = 1
            for a, b in zip(row, row[1:] + [None]):
                if a == b:
                    run += 1
                else:
                    p += run - 2 if run >= 5 else 0
                    run = 1
            s = "".join(map(str, row))
            p += 40 * (s.count("10111010000") + s.count("00001011101"))
    for r in range(N - 1):
        for c in range(N - 1):
            p += 3 * (m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1])
    dark = sum(map(sum, m)) * 100 / N ** 2
    return p + 10 * int(abs(dark - 50) // 5)


def matrix(text):
    raw = text.encode()
    if len(raw) > 78:
        raise ValueError("too long for this QR code")
    bits = "0100" + format(len(raw), "08b") + "".join(format(b, "08b") for b in raw)
    bits += "0" * min(4, DATA * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[i % 2] for i in range(DATA - len(data))]
    stream = "".join(format(b, "08b") for b in data + _ecc(data)) + "0" * 7

    m = [[None] * N for _ in range(N)]
    for r0, c0 in ((0, 0), (0, N - 7), (N - 7, 0)):  # the three big corner squares
        for r in range(-1, 8):
            for c in range(-1, 8):
                if 0 <= r0 + r < N and 0 <= c0 + c < N:
                    ring = max(abs(r - 3), abs(c - 3))
                    m[r0 + r][c0 + c] = int(ring in (0, 1, 3))
    for r in range(-2, 3):  # the small square
        for c in range(-2, 3):
            m[26 + r][26 + c] = int(max(abs(r), abs(c)) != 1)
    for i in range(8, N - 8):
        m[6][i] = m[i][6] = int(i % 2 == 0)
    fmt_a = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    fmt_b = [(N - 1 - i, 8) for i in range(7)] + [(8, N - 8 + i) for i in range(8)]
    for r, c in fmt_a + fmt_b:
        m[r][c] = 0
    m[N - 8][8] = 1

    free = []
    col, up = N - 1, True
    while col > 0:
        if col == 6:
            col -= 1
        for r in (range(N - 1, -1, -1) if up else range(N)):
            for c in (col, col - 1):
                if m[r][c] is None:
                    free.append((r, c))
        up, col = not up, col - 2

    best = None
    for k, mask in enumerate(MASKS):
        t = [row[:] for row in m]
        for (r, c), b in zip(free, stream):
            t[r][c] = int(b) ^ int(mask(r, c))
        v = (1 << 3) | k  # 01 = level L
        rem = v << 10
        for i in range(14, 9, -1):
            if rem >> i & 1:
                rem ^= 0x537 << (i - 10)
        f = format(((v << 10) | rem) ^ 0x5412, "015b")
        for spots in (fmt_a, fmt_b):
            for (r, c), b in zip(spots, f):
                t[r][c] = int(b)
        p = _penalty(t)
        if best is None or p < best[0]:
            best = (p, t)
    return best[1]


def svg(text):
    path = "".join(f"M{c + 4} {r + 4}h1v1h-1z" for r, row in enumerate(matrix(text)) for c, v in enumerate(row) if v)
    s = N + 8
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {s} {s}" shape-rendering="crispEdges">'
            f'<rect width="{s}" height="{s}" fill="#fff"/><path d="{path}" fill="#000"/></svg>')
