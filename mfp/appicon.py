"""The app icon (rounded blue glass square with a printer), drawn with Pillow.

Used for the .exe icon (scripts/make_icon.py) and the notification-area (tray) icon at run time.
"""
from __future__ import annotations

from PIL import Image, ImageDraw, ImageFilter

S = 512


def draw(size: int = S) -> Image.Image:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    for y in range(S):
        t = y / S
        gd.line([(0, y), (S, y)], fill=(int(70 - 60 * t), int(150 - 60 * t), int(255 - 50 * t), 255))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((16, 16, S - 16, S - 16), radius=120, fill=255)
    img.paste(grad, (0, 0), mask)
    hi = Image.new("L", (S, S), 0)
    ImageDraw.Draw(hi).rounded_rectangle((40, 32, S - 40, S // 2), radius=100, fill=70)
    img.paste(Image.new("RGBA", (S, S), (255, 255, 255, 255)), (0, 0), hi.filter(ImageFilter.GaussianBlur(18)))
    d = ImageDraw.Draw(img)
    w = 26
    d.rectangle((166, 120, 346, 210), outline="white", width=w)
    d.rounded_rectangle((100, 200, 412, 360), radius=40, outline="white", width=w)
    d.rectangle((166, 300, 346, 410), fill=(30, 110, 230, 255), outline="white", width=w)
    d.ellipse((340, 238, 372, 270), fill="white")
    return img if size == S else img.resize((size, size), Image.Resampling.LANCZOS)
