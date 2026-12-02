"""Draws the app icon: an open book with a small 「譯」 badge.

    python tools/make_icon.py

Writes app.ico (desktop / right-click / pinned shortcut) and static/icon-*.png (the reader page's favicon,
which is also the taskbar icon of its app window). Needs Pillow and a CJK bold font (Microsoft JhengHei on
Windows; pass another .ttc/.ttf as the first argument elsewhere)."""
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
FONT = sys.argv[1] if len(sys.argv) > 1 else r"C:\Windows\Fonts\msjhbd.ttc"
S = 1024  # drawn large, scaled down for every size

BG = (47, 92, 196)        # deep blue tile
PAGE = (255, 255, 255)
PAGE_SHADE = (222, 230, 246)
LINE = (168, 186, 222)
BADGE = (242, 140, 40)    # orange: stands out next to the browser's own blue icons


def draw() -> Image.Image:
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([40, 40, S - 40, S - 40], radius=200, fill=BG)

    # open book: two pages that rise toward the outer edges, a spine in the middle
    cx, top, bot = S // 2, 270, 760
    left = [(cx, top + 40), (190, top - 10), (190, bot - 30), (cx, bot)]
    right = [(cx, top + 40), (S - 190, top - 10), (S - 190, bot - 30), (cx, bot)]
    # page edges under the covers: a thin shaded layer
    d.polygon([(cx, bot + 26), (170, bot - 6), (170, top + 10), (cx, top + 64)], fill=PAGE_SHADE)
    d.polygon([(cx, bot + 26), (S - 170, bot - 6), (S - 170, top + 10), (cx, top + 64)], fill=PAGE_SHADE)
    d.polygon(left, fill=PAGE)
    d.polygon(right, fill=PAGE)
    d.line([(cx, top + 40), (cx, bot)], fill=LINE, width=10)
    # text lines on both pages (follow the page slope)
    for k in range(4):
        y = top + 95 + k * 78
        d.line([(250, y - 12), (cx - 50, y + 22)], fill=LINE, width=22)
        if k < 2:  # the right page's lower part stays free for the badge
            d.line([(cx + 50, y + 22), (S - 250, y - 12)], fill=LINE, width=22)

    # 「譯」 badge, bottom right, over the corner of the right page
    r, bx, by = 190, S - 285, S - 290
    d.ellipse([bx - r - 18, by - r - 18, bx + r + 18, by + r + 18], fill=BG)  # gap ring
    d.ellipse([bx - r, by - r, bx + r, by + r], fill=BADGE)
    font = ImageFont.truetype(FONT, 250)
    d.text((bx, by + 6), "譯", font=font, fill=(255, 255, 255), anchor="mm")
    return im


def main():
    im = draw()
    sizes = [16, 24, 32, 48, 64, 128, 256]
    im.resize((256, 256), Image.LANCZOS).save(ROOT / "app.ico", sizes=[(s, s) for s in sizes])
    for s in (32, 192, 512):
        im.resize((s, s), Image.LANCZOS).save(ROOT / "static" / f"icon-{s}.png")
    print("wrote app.ico and static/icon-{32,192,512}.png")


if __name__ == "__main__":
    main()
