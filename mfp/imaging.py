"""Page rendering and image processing shared by the agent and the server.

Everything here works on Pillow images and has no Windows dependency, so it runs in tests.
"""
from __future__ import annotations

import datetime as dt
import io
import textwrap
from pathlib import Path
from typing import Iterable, Iterator

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageStat

MM_PER_INCH = 25.4
PAPER_MM = {
    "A4": (210, 297), "A5": (148, 210), "A6": (105, 148), "B5": (182, 257),
    "Letter": (215.9, 279.4), "Legal": (215.9, 355.6),
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"}
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".log"}
SUPPORTED_SUFFIXES = IMAGE_SUFFIXES | TEXT_SUFFIXES | {".pdf"}

_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msjh.ttc", r"C:\Windows\Fonts\msjhl.ttc", r"C:\Windows\Fonts\mingliu.ttc",
    r"C:\Windows\Fonts\msyh.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
]


def font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """A font that can draw Traditional Chinese when one is installed."""
    for path in _FONT_CANDIDATES:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size)


def paper_px(paper: str, dpi: int) -> tuple[int, int]:
    w_mm, h_mm = PAPER_MM.get(paper, PAPER_MM["A4"])
    return round(w_mm / MM_PER_INCH * dpi), round(h_mm / MM_PER_INCH * dpi)


# ---------------------------------------------------------------- documents → page images

def render_pdf(path: Path, dpi: int) -> Iterator[Image.Image]:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(path))
    try:
        for page in pdf:
            yield page.render(scale=dpi / 72).to_pil().convert("RGB")
            page.close()
    finally:
        pdf.close()


def render_text(text: str, paper: str = "A4", dpi: int = 150, size_pt: float = 11) -> list[Image.Image]:
    """Lay plain text out on pages with 15 mm margins."""
    w, h = paper_px(paper, dpi)
    margin = round(15 / MM_PER_INCH * dpi)
    px = max(8, round(size_pt / 72 * dpi))
    fnt = font(px)
    line_h = round(px * 1.5)
    # Wrap by measured width so CJK (full-width) and Latin both fit.
    max_w = w - 2 * margin
    lines: list[str] = []
    for para in text.replace("\r\n", "\n").split("\n"):
        if not para:
            lines.append("")
            continue
        current = ""
        for ch in para:
            if fnt.getlength(current + ch) > max_w:
                lines.append(current)
                current = ch
            else:
                current += ch
        lines.append(current)
    per_page = max(1, (h - 2 * margin) // line_h)
    pages = []
    for start in range(0, max(1, len(lines)), per_page):
        img = Image.new("RGB", (w, h), "white")
        d = ImageDraw.Draw(img)
        for i, line in enumerate(lines[start:start + per_page]):
            d.text((margin, margin + i * line_h), line, fill="black", font=fnt)
        pages.append(img)
    return pages


def load_pages(path: Path, dpi: int, paper: str = "A4") -> list[Image.Image]:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return list(render_pdf(path, dpi))
    if suffix in IMAGE_SUFFIXES:
        img = Image.open(path)
        frames = []
        for i in range(getattr(img, "n_frames", 1)):
            img.seek(i)
            frames.append(ImageOps.exif_transpose(img.convert("RGB")))
        return frames
    if suffix in TEXT_SUFFIXES:
        return render_text(path.read_text(encoding="utf-8", errors="replace"), paper, dpi)
    raise ValueError(f"不支援的檔案格式：{suffix}")


def count_pages(path: Path) -> int:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(str(path))
        try:
            return len(pdf)
        finally:
            pdf.close()
    if suffix in IMAGE_SUFFIXES:
        return getattr(Image.open(path), "n_frames", 1)
    return len(load_pages(path, 50))


def fit(img: Image.Image, box_w: int, box_h: int, mode: str = "fit") -> tuple[Image.Image, tuple[int, int]]:
    """Scale an image into a box. Returns the scaled image and its top-left offset in the box.

    mode: fit (whole image visible), fill (cover the box, crop overflow), none (original pixels).
    Landscape content on a portrait box is rotated first.
    """
    if (img.width > img.height) != (box_w > box_h) and mode != "none":
        img = img.rotate(90, expand=True)
    if mode == "none":
        scaled = img
    elif mode == "fill":
        scaled = ImageOps.fit(img, (box_w, box_h), Image.Resampling.LANCZOS)
    else:
        ratio = min(box_w / img.width, box_h / img.height)
        scaled = img.resize((max(1, round(img.width * ratio)), max(1, round(img.height * ratio))),
                            Image.Resampling.LANCZOS)
    return scaled, ((box_w - scaled.width) // 2, (box_h - scaled.height) // 2)


def compose_on_page(img: Image.Image, paper: str, dpi: int, mode: str = "fit",
                    margin_mm: float = 3) -> Image.Image:
    w, h = paper_px(paper, dpi)
    m = round(margin_mm / MM_PER_INCH * dpi)
    scaled, (x, y) = fit(img, w - 2 * m, h - 2 * m, mode)
    page = Image.new("RGB", (w, h), "white")
    page.paste(scaled.crop((0, 0, min(scaled.width, w - 2 * m), min(scaled.height, h - 2 * m))), (m + x, m + y))
    return page


# ---------------------------------------------------------------- ink coverage

def coverage(img: Image.Image) -> dict[str, float]:
    """Approximate CMYK ink coverage as % of the page area (ISO 5% page ≈ 5).

    Uses grey-component replacement: K = min(C, M, Y), then C/M/Y minus K.
    """
    small = img.convert("RGB")
    small.thumbnail((600, 600))
    r, g, b = small.split()
    c, m, y = (ImageOps.invert(ch) for ch in (r, g, b))
    k = ImageChops.darker(ImageChops.darker(c, m), y)
    out = {}
    for name, ch in (("C", ImageChops.subtract(c, k)), ("M", ImageChops.subtract(m, k)),
                     ("Y", ImageChops.subtract(y, k)), ("K", k)):
        out[name] = round(ImageStat.Stat(ch).mean[0] / 255 * 100, 3)
    return out


def add_coverage(total: dict[str, float], page: dict[str, float]) -> dict[str, float]:
    return {k: round(total.get(k, 0) + v, 3) for k, v in page.items()}


# ---------------------------------------------------------------- scans

def content_box(img: Image.Image, threshold: int = 235, margin_px: int = 8) -> tuple[int, int, int, int] | None:
    """Pixel box around everything darker than the white scanner background (None for a blank page)."""
    gray = img.convert("L")
    bbox = gray.point(lambda v: 255 if v < threshold else 0).getbbox()
    if not bbox:
        return None
    l, t, r, b = bbox
    return max(0, l - margin_px), max(0, t - margin_px), min(img.width, r + margin_px), min(img.height, b + margin_px)


def autocrop(img: Image.Image, threshold: int = 235, margin_px: int = 8) -> Image.Image:
    """Trim the white scanner background around a card, receipt or photo."""
    box = content_box(img, threshold, margin_px)
    return img.crop(box) if box else img


def crop_fraction(img: Image.Image, left: float, top: float, right: float, bottom: float) -> Image.Image:
    """Crop by fractions of the width/height (0–1), as chosen on a preview of any size."""
    w, h = img.size
    l, t = max(0, round(left * w)), max(0, round(top * h))
    r, b = min(w, max(l + 1, round(right * w))), min(h, max(t + 1, round(bottom * h)))
    return img.crop((l, t, r, b))


def original_path(path: Path) -> Path:
    """Where the untouched scan is kept once a page has been rotated or cropped."""
    return path.with_name(f"{path.stem}.orig{path.suffix}")


def is_blank(img: Image.Image, threshold: int = 235, min_ink_ratio: float = 0.002) -> bool:
    gray = img.convert("L")
    gray.thumbnail((400, 400))
    hist = gray.histogram()
    dark = sum(hist[:threshold])
    return dark / max(1, gray.width * gray.height) < min_ink_ratio


def images_to_pdf(images: Iterable[Image.Image], dpi: int) -> bytes:
    images = [i.convert("RGB") for i in images]
    if not images:
        raise ValueError("沒有頁面")
    buf = io.BytesIO()
    images[0].save(buf, "PDF", resolution=dpi, save_all=True, append_images=images[1:])
    return buf.getvalue()


def encode(img: Image.Image, fmt: str = "png", quality: int = 85) -> bytes:
    buf = io.BytesIO()
    if fmt == "jpg":
        img.convert("RGB").save(buf, "JPEG", quality=quality, optimize=True)
    else:
        img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------- composed pages

def id_copy_page(front: Image.Image, back: Image.Image, scan_dpi: int, watermark: str = "",
                 out_dpi: int = 300) -> Image.Image:
    """Front and back of a card at true size on one A4 page, with an optional diagonal watermark."""
    page_w, page_h = paper_px("A4", out_dpi)
    page = Image.new("RGB", (page_w, page_h), "white")
    scale = out_dpi / scan_dpi
    gap = round(15 / MM_PER_INCH * out_dpi)
    cards = []
    for side in (front, back):
        card = autocrop(side)
        cards.append(card.resize((max(1, round(card.width * scale)), max(1, round(card.height * scale))),
                                 Image.Resampling.LANCZOS))
    total_h = sum(c.height for c in cards) + gap
    y = max(gap, (page_h // 2 - total_h) // 2 + gap)
    for card in cards:
        page.paste(card, ((page_w - card.width) // 2, y))
        y += card.height + gap
    if watermark:
        page = add_watermark(page, watermark, out_dpi)
    return page


def add_watermark(page: Image.Image, text: str, dpi: int) -> Image.Image:
    size = round(9 / 72 * dpi * 2)
    fnt = font(size)
    tile_w = int(fnt.getlength(text)) + size * 3
    layer = Image.new("RGBA", (page.width * 2, page.height * 2), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for row, yy in enumerate(range(0, layer.height, size * 4)):
        offset = (row % 2) * tile_w // 2
        for xx in range(-tile_w, layer.width, tile_w):
            d.text((xx + offset, yy), text, font=fnt, fill=(90, 90, 90, 90))
    layer = layer.rotate(30, resample=Image.Resampling.BICUBIC)
    left, top = (layer.width - page.width) // 2, (layer.height - page.height) // 2
    layer = layer.crop((left, top, left + page.width, top + page.height))
    out = page.convert("RGBA")
    out.alpha_composite(layer)
    return out.convert("RGB")


def maintenance_page(dpi: int = 150, when: dt.datetime | None = None) -> Image.Image:
    """A small C/M/Y/K patch row that keeps every nozzle wet (< 0.5% coverage per colour)."""
    w, h = paper_px("A4", dpi)
    page = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(page)
    mm = dpi / MM_PER_INCH
    x0, y0, side, gap = round(15 * mm), round(15 * mm), round(8 * mm), round(4 * mm)
    for i, color in enumerate([(0, 255, 255), (255, 0, 255), (255, 255, 0), (0, 0, 0)]):
        x = x0 + i * (side + gap)
        d.rectangle((x, y0, x + side, y0 + side), fill=color)
    stamp = (when or dt.datetime.now()).strftime("%Y-%m-%d %H:%M")
    d.text((x0, y0 + side + gap), f"噴頭保養 {stamp}", fill="black", font=font(round(9 / 72 * dpi)))
    return page


def nozzle_pattern_page(dpi: int = 300) -> Image.Image:
    """Fine line grid per colour; a scan of it shows missing lines as gaps."""
    w, h = paper_px("A4", dpi)
    page = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(page)
    mm = dpi / MM_PER_INCH
    x0, y0 = round(15 * mm), round(15 * mm)
    block_w, block_h = round(40 * mm), round(12 * mm)
    for i, color in enumerate([(0, 0, 0), (0, 255, 255), (255, 0, 255), (255, 255, 0)]):
        top = y0 + i * (block_h + round(6 * mm))
        for k in range(0, block_w, max(2, round(dpi / 100))):
            d.line((x0 + k, top, x0 + k, top + block_h), fill=color, width=1)
    d.text((x0, y0 + 4 * (block_h + round(6 * mm))), "噴嘴檢查頁", fill="black", font=font(round(10 / 72 * dpi)))
    return page


def wrap_title(text: str, width: int = 40) -> str:
    return "\n".join(textwrap.wrap(text, width)) or text
