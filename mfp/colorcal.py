"""Copy colour calibration: print a patch chart, scan it back, fit a correction for copies.

A copy goes scanner → printer. Printing a chart of known colours and scanning the result measures
what the printer (seen through the scanner) does to each colour. The fitted correction maps
"what came out" back to "what had to be sent", so applying it to a scan before printing makes the
copy look like the original.

Model: one tone curve per channel (from the grey ramp: density and gamma) followed by a 3×4 colour
matrix (from every patch: hue cross-talk), regularised toward identity. Pure Pillow, no numpy.
"""
from __future__ import annotations

import datetime as dt
import math
import random
from typing import Any

from PIL import Image, ImageDraw, ImageStat

from mfp import imaging

PAGE_MM = (210.0, 297.0)
MARK_MM = 8.0                       # side of the black corner squares
MARK_CENTERS = [(14.0, 14.0), (196.0, 14.0), (14.0, 283.0), (196.0, 283.0)]
SEARCH_MM = 32.0                    # corner window searched for each square
GRID = (8, 10)                      # columns, rows
GRID_BOX = (20.0, 40.0, 190.0, 262.0)
PATCH_MM = 16.0
SAMPLE_MM = 8.0                     # centre area averaged per patch

_CHECKER = [  # approximate sRGB of common reference colours (skin, sky, foliage, …)
    (115, 82, 68), (194, 150, 130), (98, 122, 157), (87, 108, 67), (133, 128, 177), (103, 189, 170),
    (214, 126, 44), (80, 91, 166), (193, 90, 99), (94, 60, 108), (157, 188, 64), (224, 163, 46),
    (56, 61, 150), (70, 148, 73), (175, 54, 60), (231, 199, 31), (187, 86, 149), (8, 133, 161),
]


class CalibrationError(Exception):
    """The scan cannot be used; the message tells the person what to do."""


def patch_colors() -> list[tuple[int, int, int]]:
    """80 target colours: 16-step grey ramp, tints and shades of the six primaries, reference colours."""
    out = [(v, v, v) for v in (round(i * 255 / 15) for i in range(16))]
    hues = [(1, 0, 0), (0, 1, 0), (0, 0, 1), (0, 1, 1), (1, 0, 1), (1, 1, 0)]
    for hue in hues:
        for s in (0.25, 0.5, 0.75, 1.0):
            out.append(tuple(round(255 - s * (255 - 255 * c)) for c in hue))
    for hue in hues:
        out.append(tuple(round(127 * c) for c in hue))
    out += _CHECKER
    rng = random.Random(4260)
    while len(out) < GRID[0] * GRID[1]:
        out.append((rng.randrange(256), rng.randrange(256), rng.randrange(256)))
    return out


def patch_centers_mm() -> list[tuple[float, float]]:
    x0, y0, x1, y1 = GRID_BOX
    cols, rows = GRID
    pw, ph = (x1 - x0) / cols, (y1 - y0) / rows
    return [(x0 + (i % cols + 0.5) * pw, y0 + (i // cols + 0.5) * ph) for i in range(cols * rows)]


# ---------------------------------------------------------------- chart
def chart_page(dpi: int = 300, when: dt.datetime | None = None) -> Image.Image:
    w, h = imaging.paper_px("A4", dpi)
    page = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(page)
    mm = dpi / imaging.MM_PER_INCH

    def box(cx: float, cy: float, side: float) -> tuple[int, int, int, int]:
        return (round((cx - side / 2) * mm), round((cy - side / 2) * mm),
                round((cx + side / 2) * mm) - 1, round((cy + side / 2) * mm) - 1)

    for cx, cy in MARK_CENTERS:
        d.rectangle(box(cx, cy, MARK_MM), fill="black")
    for (cx, cy), color in zip(patch_centers_mm(), patch_colors()):
        d.rectangle(box(cx, cy, PATCH_MM), fill=color,
                    outline=(200, 200, 200) if min(color) >= 240 else None)  # keep the white patch visible
    big, small = imaging.font(round(14 / 72 * dpi)), imaging.font(round(9 / 72 * dpi))
    stamp = (when or dt.datetime.now()).strftime("%Y-%m-%d %H:%M")
    d.text((round(38 * mm), round(10 * mm)), "色彩校正頁", fill="black", font=big)
    d.text((round(38 * mm), round(20 * mm)), f"列印時間 {stamp}・請勿縮放", fill=(90, 90, 90), font=small)
    for i, line in enumerate(["下一步：等墨水乾約 1 分鐘，把這張紙「印字面朝下」放在掃描玻璃上，",
                              "對齊玻璃角落的箭頭標記，蓋上上蓋，再到手機按「掃描校正頁」。"]):
        d.text((round(38 * mm), round((268 + i * 6) * mm)), line, fill="black", font=small)
    return page


# ---------------------------------------------------------------- small linear algebra
def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            raise CalibrationError("量測資料不足，請重新列印校正頁再試一次")
        m[col], m[piv] = m[piv], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                m[r] = [x - f * y for x, y in zip(m[r], m[col])]
    return [m[i][n] / m[i][i] for i in range(n)]


def _lstsq(rows: list[list[float]], ys: list[float], ridge: float = 0.0,
           prior: list[float] | None = None) -> list[float]:
    """min Σ(row·w − y)² + ridge·|w − prior|²."""
    k = len(rows[0])
    prior = prior or [0.0] * k
    ata = [[sum(r[i] * r[j] for r in rows) + (ridge if i == j else 0.0) for j in range(k)] for i in range(k)]
    aty = [sum(r[i] * y for r, y in zip(rows, ys)) + ridge * prior[i] for i in range(k)]
    return _solve(ata, aty)


# ---------------------------------------------------------------- measuring a scan
def _find_mark(gray: Image.Image, corner: tuple[float, float], px_per_mm: float) -> tuple[float, float]:
    win = round(SEARCH_MM * px_per_mm)
    left = 0 if corner[0] < PAGE_MM[0] / 2 else max(0, gray.width - win)
    top = 0 if corner[1] < PAGE_MM[1] / 2 else max(0, gray.height - win)
    crop = gray.crop((left, top, min(gray.width, left + win), min(gray.height, top + win)))
    lo, hi = crop.getextrema()
    if hi - lo < 80:
        raise CalibrationError("找不到校正頁四角的黑色方塊。請確認校正頁「印字面朝下」放在玻璃上，並對齊角落")
    cut = (lo + hi) / 2
    sx = sy = n = 0
    w = crop.width
    for i, v in enumerate(crop.tobytes()):  # mode "L": one byte per pixel
        if v < cut:
            sx += i % w
            sy += i // w
            n += 1
    if n < (MARK_MM * px_per_mm * 0.5) ** 2:
        raise CalibrationError("四角的黑色方塊太小或被裁掉了，請把校正頁對齊玻璃角落後重新掃描")
    return left + sx / n + 0.5, top + sy / n + 0.5


def measure(scan: Image.Image, dpi: int) -> list[tuple[float, float, float]]:
    """Measured RGB of every patch, in patch_colors() order. Handles a page placed upside down."""
    img = scan.convert("RGB")
    gray = img.convert("L")
    px_per_mm = dpi / imaging.MM_PER_INCH
    found = [_find_mark(gray, c, px_per_mm) for c in MARK_CENTERS]
    # affine chart mm → scan px from the four squares
    rows = [[x, y, 1.0] for x, y in MARK_CENTERS]
    au = _lstsq(rows, [u for u, _ in found])
    av = _lstsq(rows, [v for _, v in found])
    scale = math.hypot(au[0], av[0])
    if not 0.85 * px_per_mm < scale < 1.15 * px_per_mm:
        raise CalibrationError("校正頁的大小不對，請用 100% 原尺寸列印（不要縮放）後重新掃描")
    half = SAMPLE_MM / 2 * scale

    def sample(x: float, y: float) -> tuple[float, float, float]:
        u = au[0] * x + au[1] * y + au[2]
        v = av[0] * x + av[1] * y + av[2]
        crop = img.crop((round(u - half), round(v - half), round(u + half), round(v + half)))
        return tuple(float(c) for c in ImageStat.Stat(crop).median)  # type: ignore[return-value]

    centers = patch_centers_mm()
    upright = [sample(x, y) for x, y in centers]
    flipped = [sample(PAGE_MM[0] - x, PAGE_MM[1] - y) for x, y in centers]
    target_l = [_luma(t) for t in patch_colors()]
    best = max((upright, flipped), key=lambda m: _corr(target_l, [_luma(c) for c in m]))
    if _corr(target_l, [_luma(c) for c in best]) < 0.8:
        raise CalibrationError("掃到的不像校正頁。請放入剛印出的色彩校正頁再掃描一次")
    return best


def _luma(c) -> float:
    return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]


def _corr(a: list[float], b: list[float]) -> float:
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    va = math.sqrt(sum((x - ma) ** 2 for x in a))
    vb = math.sqrt(sum((y - mb) ** 2 for y in b))
    return cov / (va * vb) if va and vb else 0.0


# ---------------------------------------------------------------- colour difference
def _lab(c) -> tuple[float, float, float]:
    def lin(v: float) -> float:
        v = min(max(v, 0.0), 255.0) / 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(v) for v in c)
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    fx, fy, fz = f(x), f(y), f(z)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def delta_e(a, b) -> float:
    """CIE76 ΔE between two sRGB colours (≈2 is barely visible, >10 is obvious)."""
    return math.dist(_lab(a), _lab(b))


# ---------------------------------------------------------------- fitting and applying
def _curve(points: list[tuple[float, float]]) -> list[int]:
    """Monotone 256-entry LUT through (measured, target) points, extended to 0 and 255."""
    pts: list[tuple[float, float]] = []
    for m, t in sorted(points, key=lambda p: p[1]):
        if not pts or m > pts[-1][0] + 0.5:
            pts.append((m, t))
    if len(pts) < 4:
        raise CalibrationError("灰階色塊量不出差異，可能墨水不足或噴嘴堵塞；請先做噴嘴檢查")
    if pts[0][0] > 0:
        pts.insert(0, (0.0, 0.0))
    if pts[-1][0] < 255:
        pts.append((255.0, 255.0))
    lut, j = [], 0
    for x in range(256):
        while j < len(pts) - 2 and x > pts[j + 1][0]:
            j += 1
        (m0, t0), (m1, t1) = pts[j], pts[j + 1]
        lut.append(round(min(255.0, max(0.0, t0 + (t1 - t0) * (x - m0) / (m1 - m0)))))
    return lut


def _apply_one(profile: dict, c) -> tuple[float, float, float]:
    luts, mx = profile["luts"], profile["matrix"]
    v = [luts[ch][min(255, max(0, round(c[ch])))] for ch in range(3)]
    return tuple(min(255.0, max(0.0, mx[4 * r] * v[0] + mx[4 * r + 1] * v[1] + mx[4 * r + 2] * v[2] + mx[4 * r + 3]))
                 for r in range(3))  # type: ignore[return-value]


def fit(measured: list[tuple[float, float, float]]) -> dict[str, Any]:
    targets = patch_colors()
    grey = [(m, t) for m, t in zip(measured, targets) if t[0] == t[1] == t[2]]
    luts = [_curve([(m[ch], t[ch]) for m, t in grey]) for ch in range(3)]
    rows = [[*(float(luts[ch][min(255, max(0, round(m[ch])))]) for ch in range(3)), 1.0] for m in measured]
    ridge = 0.02 * sum(sum(v * v for v in r[:3]) for r in rows) / 3
    matrix: list[float] = []
    for ch in range(3):
        prior = [1.0 if i == ch else 0.0 for i in range(3)] + [0.0]
        matrix += _lstsq(rows, [float(t[ch]) for t in targets], ridge, prior)
    profile: dict[str, Any] = {"luts": luts, "matrix": [round(v, 5) for v in matrix]}
    before = sum(delta_e(t, m) for t, m in zip(targets, measured)) / len(targets)
    after = sum(delta_e(t, _apply_one(profile, m)) for t, m in zip(targets, measured)) / len(targets)
    profile.update(patches=len(targets), delta_e_before=round(before, 1), delta_e_after=round(after, 1))
    return profile


def calibrate(scan: Image.Image, dpi: int) -> dict[str, Any]:
    return fit(measure(scan, dpi))


def apply(img: Image.Image, profile: dict) -> Image.Image:
    """Correct a scanned original so the printed copy matches it."""
    luts = profile["luts"]
    rgb = img.convert("RGB").point(luts[0] + luts[1] + luts[2])
    return rgb.convert("RGB", tuple(profile["matrix"]))
