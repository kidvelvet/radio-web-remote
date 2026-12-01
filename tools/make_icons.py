"""Make the app icons from the master picture, tools/icon-master.png.

Run: uv run --with pillow python tools/make_icons.py [new-picture]

Given a new picture (a rounded square on a white background), it first
writes a new master with the white around the rounded square made
transparent. Then it writes the sizes the pages and the manifest use to
src/radio_web_remote/static/icons/. Pillow is needed only here, not by the app.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
MASTER = ROOT / "tools" / "icon-master.png"
OUT = ROOT / "src" / "radio_web_remote" / "static" / "icons"
MASTER_SIZE = 1024
WHITE_LEVEL = 150  # a border pixel brighter than this in every channel is background
EDGE = (1, 3, 6)  # the icon's black rim, for pixels half rim, half white
# iOS draws transparent corners black and rounds the corners itself, so its
# icon gets the rim colour there instead of transparency.
IOS_FILL = (1, 3, 6)
SIZES = {"icon-512.png": 512, "icon-192.png": 192, "favicon-32.png": 32}
IOS = ("apple-touch-icon.png", 180)
SENTINEL = (255, 0, 255)


def strip_white(src: Path) -> Image.Image:
    rgb = Image.open(src).convert("RGB")
    w, h = rgb.size
    marked = rgb.copy()
    border = (
        [(x, 0) for x in range(w)]
        + [(x, h - 1) for x in range(w)]
        + [(0, y) for y in range(h)]
        + [(w - 1, y) for y in range(h)]
    )
    for p in border:
        px = marked.getpixel(p)
        if px != SENTINEL and min(px) > WHITE_LEVEL:
            ImageDraw.floodfill(marked, p, SENTINEL, thresh=255 - WHITE_LEVEL)
    bg = Image.eval(marked, lambda v: 0).convert("L")
    bg.putdata([255 if px == SENTINEL else 0 for px in _pixels(marked)])
    out = rgb.convert("RGBA")
    data = list(_pixels(out))
    bgd = list(_pixels(bg))
    near = list(_pixels(bg.filter(_dilate(5))))  # the 2 px just inside the background
    for i, px in enumerate(data):
        if bgd[i]:
            data[i] = (*EDGE, 0)
        elif near[i]:
            lum = sum(px[:3]) / 3
            alpha = max(0, min(255, round((255 - lum) / (255 - EDGE[0]) * 255)))
            data[i] = (*EDGE, alpha)
    out.putdata(data)
    box = out.getbbox()
    if box:
        out = out.crop(box)
    return out.resize((MASTER_SIZE, MASTER_SIZE), Image.LANCZOS)


def _pixels(img: Image.Image):
    get = getattr(img, "get_flattened_data", None)  # Pillow 12.1+; getdata before
    return get() if get else img.getdata()


def _dilate(size: int):
    from PIL import ImageFilter

    return ImageFilter.MaxFilter(size)


def write_sizes(master: Image.Image) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, size in SIZES.items():
        master.resize((size, size), Image.LANCZOS).save(OUT / name, optimize=True)
        print("wrote", OUT / name)
    name, size = IOS
    flat = Image.new("RGBA", master.size, (*IOS_FILL, 255))
    flat.alpha_composite(master)
    flat.convert("RGB").resize((size, size), Image.LANCZOS).save(OUT / name, optimize=True)
    print("wrote", OUT / name)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        strip_white(Path(sys.argv[1])).save(MASTER, optimize=True)
        print("wrote", MASTER)
    write_sizes(Image.open(MASTER).convert("RGBA"))
