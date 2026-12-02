"""Render real captured terminal output into crisp PNG 'screenshots' (2x) with PIL.

Text is the captured bytes verbatim; this only draws window chrome and colours known line
shapes. Glyphs are placed cell by cell so box-drawing art lines up like a real terminal:
ASCII and box characters take one cell from Cascadia Mono, CJK takes two from 微软雅黑.
"""
from __future__ import annotations

from PIL import Image, ImageDraw, ImageFont

MONO = "C:/Windows/Fonts/CascadiaMono.ttf"
MONO_B = "C:/Windows/Fonts/CascadiaMono.ttf"
CJK = "C:/Windows/Fonts/msyh.ttc"

INK = (31, 41, 51)
MUTED = (110, 122, 138)
BLUE = (11, 79, 158)
GREEN = (22, 122, 72)
RED = (176, 58, 46)
ORANGE = (150, 94, 16)
BG = (255, 255, 255)
BAR = (243, 244, 246)

SCALE = 2


def _cjk(ch: str) -> bool:
    return ord(ch) >= 0x2E80


def render(title: str, lines: list[tuple[str, str]], out: str,
           cols: int = 112, font_px: int = 15) -> None:
    fs = font_px * SCALE
    fnt = ImageFont.truetype(MONO, fs)
    fb = ImageFont.truetype(MONO_B, fs)
    cf = ImageFont.truetype(CJK, int(fs * 1.02))
    cf_b = ImageFont.truetype(CJK, int(fs * 1.02))
    cw = fnt.getlength("M")
    lh = int(fs * 1.45)
    pad_x, pad_top, pad_bottom = 22 * SCALE, 10 * SCALE, 20 * SCALE

    wrapped: list[tuple[str, str]] = []
    for text, kind in lines:
        while len(text) > cols:
            wrapped.append((text[:cols], kind))
            text = "  " + text[cols:]
        wrapped.append((text, kind))

    width = int(cols * cw) + 2 * pad_x
    header = 36 * SCALE
    height = header + pad_top + lh * len(wrapped) + pad_bottom

    img = Image.new("RGB", (width, height), BG)
    d = ImageDraw.Draw(img)

    d.rounded_rectangle([0, 0, width - 1, height - 1], radius=8 * SCALE, fill=BG,
                        outline=(222, 226, 230), width=SCALE)
    d.rounded_rectangle([0, 0, width - 1, header], radius=8 * SCALE, fill=BAR)
    d.rectangle([0, header - 8 * SCALE, width, header], fill=BAR)
    d.line([0, header, width, header], fill=(222, 226, 230), width=SCALE)
    for i, c in enumerate([(237, 106, 94), (245, 191, 79), (97, 197, 84)]):
        x = 14 * SCALE + i * 18 * SCALE
        d.ellipse([x, header // 2 - 5 * SCALE, x + 10 * SCALE, header // 2 + 5 * SCALE], fill=c)
    tf = ImageFont.truetype(CJK, 12 * SCALE)
    d.text((width // 2, header // 2), title, font=tf, fill=(90, 100, 112), anchor="mm")

    def draw_line(text: str, y: int, color, bold: bool, x0: float) -> None:
        fa = fb if bold else fnt
        ca = cf_b if bold else cf
        col = 0
        for ch in text:
            x = x0 + col * cw
            if _cjk(ch):
                gw = d.textlength(ch, font=ca)
                d.text((x + max(0.0, (2 * cw - gw) / 2), y), ch, font=ca, fill=color)
                col += 2
            else:
                d.text((x, y), ch, font=fa, fill=color)
                col += 1

    y = header + pad_top
    for text, kind in wrapped:
        if kind == "prompt":
            head, sep, rest = text.partition(">")
            if sep:
                draw_line(head + ">", y, BLUE, True, pad_x)
                draw_line(rest, y, INK, True, pad_x + (len(head) + 1) * cw)
            else:
                draw_line(text, y, INK, True, pad_x)
            y += lh
            continue
        color = {"pass": GREEN, "fail": RED, "head": MUTED, "note": ORANGE,
                 "dim": MUTED, "cmd": INK}.get(kind, INK)
        draw_line(text, y, color, kind in ("pass", "fail", "cmd"), pad_x)
        y += lh

    img.save(out)
    print(out, img.size)
