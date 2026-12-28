#!/usr/bin/env python3
"""Генерирует фирменный логотип «Партформ Автозапчасти» (SVG + PNG-иконки).

Знак: зелёный скруглённый квадрат (градиент #5AB52A → #3A7D19)
и белый поршень (автозапчасти) с шатуном и кривошипом.
Запуск: python3 tools/make_brand_logo.py
"""
from __future__ import annotations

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

    def sx(v: float) -> float:
        return n / 2 + (v - 256) * s * scale

    def sy(v: float) -> float:
        return n / 2 + (v - 256) * s * scale

    white = Image.new("L", (n, n), 0)
    wd = ImageDraw.Draw(white)

    # цилиндр поршня
    wd.rounded_rectangle([sx(150), sy(78), sx(362), sy(300)], radius=40 * s * scale, fill=255)
    # канавки под кольца (вырезаем — просвечивает градиент)
    for y0, y1 in ((126, 148), (176, 198)):
        wd.rectangle([sx(150), sy(y0), sx(362), sy(y1)], fill=0)
    # отверстие под палец
    wd.ellipse([sx(228), sy(230), sx(284), sy(286)], fill=0)
    # шатун (сужается к кривошипу)
    wd.polygon([(sx(232), sy(286)), (sx(280), sy(286)), (sx(272), sy(386)), (sx(240), sy(386))], fill=255)
    # кривошип
    wd.ellipse([sx(190), sy(360), sx(322), sy(492)], fill=255)
    wd.ellipse([sx(232), sy(402), sx(280), sy(450)], fill=0)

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
    <mask id="pf-m">
      <rect x="150" y="78" width="212" height="222" rx="40" fill="#fff"/>
      <rect x="150" y="126" width="212" height="22" fill="#000"/>
      <rect x="150" y="176" width="212" height="22" fill="#000"/>
      <circle cx="256" cy="258" r="28" fill="#000"/>
      <polygon points="232,286 280,286 272,386 240,386" fill="#fff"/>
      <circle cx="256" cy="426" r="66" fill="#fff"/>
      <circle cx="256" cy="426" r="24" fill="#000"/>
    </mask>
  </defs>
  <rect width="512" height="512" rx="116" fill="url(#pf-g)"/>
  <rect width="512" height="512" rx="116" fill="#FFFFFF" mask="url(#pf-m)"/>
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
