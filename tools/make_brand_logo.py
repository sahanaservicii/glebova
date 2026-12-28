#!/usr/bin/env python3
"""Генерирует фирменный логотип «Партформ Автозапчасти» (SVG + PNG-иконки).

Знак: зелёный скруглённый квадрат (градиент #5AB52A → #3A7D19),
белая шестерня (автозапчасти) и буква «П» в центре.
Запуск: python3 tools/make_brand_logo.py
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
ICONS = ROOT / "www" / "icons"

C1 = (0x5A, 0xB5, 0x2A)
C2 = (0x3A, 0x7D, 0x19)


def _gradient(n: int) -> Image.Image:
    yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
    t = (xx + yy) / (2 * (n - 1))
    c1 = np.array(C1, dtype=np.float32)
    c2 = np.array(C2, dtype=np.float32)
    g = (c1[None, None, :] * (1 - t[..., None]) + c2[None, None, :] * t[..., None]).astype(np.uint8)
    return Image.fromarray(g, "RGB").convert("RGBA")


def make_icon(size: int, *, maskable: bool = False) -> Image.Image:
    """Рендер иконки size×size с 4× сглаживанием."""
    ss = 4 if size <= 256 else 2
    n = size * ss
    s = n / 512.0  # масштаб координат из пространства 512

    grad = _gradient(n)
    icon = Image.new("RGBA", (n, n), (0, 0, 0, 0))

    if maskable:
        icon.alpha_composite(grad)
        scale = 0.80  # безопасная зона maskable-иконок
    else:
        mask = Image.new("L", (n, n), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, n - 1, n - 1], radius=int(round(116 * s)), fill=255)
        icon.paste(grad, (0, 0), mask)
        scale = 1.0

    # белый слой (шестерня + буква)
    white = Image.new("L", (n, n), 0)
    wd = ImageDraw.Draw(white)
    cx = cy = n / 2

    # шестерня: 8 зубьев (скруглённые прямоугольники, повёрнутые вокруг центра)
    tooth_w, tooth_h, tooth_r = 60 * s * scale, 80 * s * scale, 16 * s * scale
    for k in range(8):
        ang = math.radians(k * 45)
        # рисуем зуб в прямоугольнике сверху от центра, затем поворачиваем слой
        layer = Image.new("L", (n, n), 0)
        ld = ImageDraw.Draw(layer)
        x0 = cx - tooth_w / 2
        y0 = cy - 196 * s * scale
        ld.rounded_rectangle([x0, y0, x0 + tooth_w, y0 + tooth_h], radius=tooth_r, fill=255)
        layer = layer.rotate(-math.degrees(ang), center=(cx, cy), resample=Image.BICUBIC)
        white = Image.fromarray(np.maximum(np.array(white), np.array(layer)))
    wd = ImageDraw.Draw(white)
    r_ring = 150 * s * scale
    wd.ellipse([cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring], fill=255)

    # внутреннее отверстие кольца (вырезаем из белой маски)
    r_hole = 106 * s * scale
    wd.ellipse([cx - r_hole, cy - r_hole, cx + r_hole, cy + r_hole], fill=0)

    # буква «П»
    bw = 40 * s * scale   # ширина стоек
    gap = 24 * s * scale  # просвет между стойками
    x_left = cx - (2 * bw + gap) / 2
    x_right = x_left + bw + gap
    top = cy - 86 * s * scale
    height = 172 * s * scale
    rr = 15 * s * scale
    wd.rounded_rectangle([x_left, top, x_left + bw, top + height], radius=rr, fill=255)
    wd.rounded_rectangle([x_right, top, x_right + bw, top + height], radius=rr, fill=255)
    wd.rounded_rectangle([x_left, top, x_right + bw, top + bw], radius=rr, fill=255)

    white_layer = Image.new("RGBA", (n, n), (255, 255, 255, 0))
    white_layer.putalpha(white)
    icon.alpha_composite(white_layer)

    return icon.resize((size, size), Image.LANCZOS)


SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512" role="img" aria-label="Партформ Автозапчасти">
  <defs>
    <linearGradient id="pf-g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#5AB52A"/>
      <stop offset="1" stop-color="#3A7D19"/>
    </linearGradient>
  </defs>
  <rect width="512" height="512" rx="116" fill="url(#pf-g)"/>
  <g transform="translate(256 256)" fill="#FFFFFF">
    <g id="pf-teeth">
      <rect x="-30" y="-196" width="60" height="80" rx="16" transform="rotate(0)"/>
      <rect x="-30" y="-196" width="60" height="80" rx="16" transform="rotate(45)"/>
      <rect x="-30" y="-196" width="60" height="80" rx="16" transform="rotate(90)"/>
      <rect x="-30" y="-196" width="60" height="80" rx="16" transform="rotate(135)"/>
      <rect x="-30" y="-196" width="60" height="80" rx="16" transform="rotate(180)"/>
      <rect x="-30" y="-196" width="60" height="80" rx="16" transform="rotate(225)"/>
      <rect x="-30" y="-196" width="60" height="80" rx="16" transform="rotate(270)"/>
      <rect x="-30" y="-196" width="60" height="80" rx="16" transform="rotate(315)"/>
    </g>
    <circle r="150" fill="#FFFFFF"/>
  </g>
  <circle cx="256" cy="256" r="106" fill="url(#pf-g)"/>
  <g fill="#FFFFFF">
    <rect x="204" y="170" width="40" height="172" rx="15"/>
    <rect x="268" y="170" width="40" height="172" rx="15"/>
    <rect x="204" y="170" width="104" height="40" rx="15"/>
  </g>
</svg>
"""


def main() -> None:
    ICONS.mkdir(parents=True, exist_ok=True)

    (ICONS / "brand-logo.svg").write_text(SVG, encoding="utf-8")
    for name in ("favicon-messenger-v1.svg", "favicon-staff-v1.svg"):
        (ICONS / name).write_text(SVG, encoding="utf-8")

    jobs = {
        "neutral-192.png": (192, False),
        "neutral-512.png": (512, False),
        "neutral-apple-180.png": (180, False),
        "neutral-maskable-512.png": (512, True),
        "icon-192.png": (192, False),
        "favicon-messenger-v1.png": (32, False),
        "favicon-staff-v1.png": (32, False),
    }
    for name, (size, maskable) in jobs.items():
        img = make_icon(size, maskable=maskable)
        img.save(ICONS / name)
        print("saved", name, img.size)

    # крупный превью-файл для отчёта/проверки
    preview = ROOT / "state" / "brand-logo-preview.png"
    if preview.parent.exists():
        make_icon(512).save(preview)
        print("saved", preview)


if __name__ == "__main__":
    main()
