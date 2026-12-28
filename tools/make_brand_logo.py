#!/usr/bin/env python3
"""Генерирует фирменный логотип «Партформ Автозапчасти» (SVG + PNG-иконки).

Знак: серый скруглённый квадрат (градиент #A3AAB3 → #4B5563),
белые фигуры: машина, колесо и ключ.
Запуск: python3 tools/make_brand_logo.py
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
ICONS = ROOT / "www" / "icons"

C1 = (0xA3, 0xAA, 0xB3)
C2 = (0x4B, 0x55, 0x63)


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
    k = (n / 512.0) * (0.80 if maskable else 1.0)

    def X(v: float) -> float:
        return n / 2 + (v - 256) * k

    grad = _gradient(n)
    icon = Image.new("RGBA", (n, n), (0, 0, 0, 0))

    if maskable:
        icon.alpha_composite(grad)
    else:
        mask = Image.new("L", (n, n), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, n - 1, n - 1], radius=int(round(116 * n / 512.0)), fill=255)
        icon.paste(grad, (0, 0), mask)

    white = Image.new("L", (n, n), 0)
    wd = ImageDraw.Draw(white)

    # ---------- машина (вид сбоку) ----------
    bx, y0, bw, h = 96.0, 70.0, 320.0, 200.0
    by, bh = y0 + h * 0.42, h * 0.36  # by=154, bh=72

    def P(pts):
        return [(X(x), X(y)) for x, y in pts]

    wd.rounded_rectangle([X(bx), X(by), X(bx + bw), X(by + bh)], radius=bh * 0.42 * k, fill=255)
    wd.polygon(P([(bx + bw * 0.18, by + bh * 0.08), (bx + bw * 0.30, y0),
                  (bx + bw * 0.70, y0), (bx + bw * 0.82, by + bh * 0.08)]), fill=255)
    # окна
    wd.polygon(P([(bx + bw * 0.26, by + bh * 0.02), (bx + bw * 0.34, y0 + h * 0.09),
                  (bx + bw * 0.47, y0 + h * 0.09), (bx + bw * 0.47, by + bh * 0.02)]), fill=0)
    wd.polygon(P([(bx + bw * 0.53, by + bh * 0.02), (bx + bw * 0.53, y0 + h * 0.09),
                  (bx + bw * 0.66, y0 + h * 0.09), (bx + bw * 0.74, by + bh * 0.02)]), fill=0)
    # колёса машины
    r = h * 0.24
    for wx in (bx + bw * 0.22, bx + bw * 0.78):
        cy = by + bh - r * 0.55 + r
        wd.ellipse([X(wx - r), X(cy - r), X(wx + r), X(cy + r)], fill=255)
        hr = r * 0.45
        wd.ellipse([X(wx - hr), X(cy - hr), X(wx + hr), X(cy + hr)], fill=0)

    # ---------- колесо ----------
    cx, cy, wr = 160.0, 392.0, 84.0
    wd.ellipse([X(cx - wr), X(cy - wr), X(cx + wr), X(cy + wr)], fill=255)
    hr = wr * 0.72
    wd.ellipse([X(cx - hr), X(cy - hr), X(cx + hr), X(cy + hr)], fill=0)
    for i in range(5):
        a = math.radians(i * 72 - 90)
        x1, y1 = cx + math.cos(a) * wr * 0.70, cy + math.sin(a) * wr * 0.70
        wd.line([X(cx), X(cy), X(x1), X(y1)], fill=255, width=max(2, int(wr * 0.16 * k)))
    hr2 = wr * 0.20
    wd.ellipse([X(cx - hr2), X(cy - hr2), X(cx + hr2), X(cy + hr2)], fill=255)

    # ---------- ключ (на отдельном слое, поворачиваем) ----------
    kcx, kcy, klen, kth = 342.0, 388.0, 186.0, 26.0
    layer = Image.new("L", (n, n), 0)
    ld = ImageDraw.Draw(layer)
    rr = klen * 0.22
    kx0 = kcx - klen / 2 + rr
    ld.ellipse([X(kx0 - rr), X(kcy - rr), X(kx0 + rr), X(kcy + rr)], fill=255)
    ld.ellipse([X(kx0 - rr * 0.45), X(kcy - rr * 0.45), X(kx0 + rr * 0.45), X(kcy + rr * 0.45)], fill=0)
    sh_x0 = kx0 + rr * 0.7
    ld.rounded_rectangle([X(sh_x0), X(kcy - kth / 2), X(sh_x0 + klen * 0.72), X(kcy + kth / 2)],
                         radius=kth * 0.3 * k, fill=255)
    tx = sh_x0 + klen * 0.45
    ld.rectangle([X(tx), X(kcy + kth / 2), X(tx + klen * 0.07), X(kcy + kth * 1.7)], fill=255)
    ld.rectangle([X(tx + klen * 0.13), X(kcy + kth / 2), X(tx + klen * 0.20), X(kcy + kth * 1.7)], fill=255)
    layer = layer.rotate(35, center=(X(kcx), X(kcy)), resample=Image.BICUBIC)
    white = Image.fromarray(np.maximum(np.array(white), np.array(layer)))

    white_layer = Image.new("RGBA", (n, n), (255, 255, 255, 0))
    white_layer.putalpha(white)
    icon.alpha_composite(white_layer)

    return icon.resize((size, size), Image.LANCZOS)


SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512" role="img" aria-label="Партформ Автозапчасти">
  <defs>
    <linearGradient id="pf-g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#A3AAB3"/>
      <stop offset="1" stop-color="#4B5563"/>
    </linearGradient>
    <mask id="pf-m">
      <!-- машина -->
      <rect x="96" y="154" width="320" height="72" rx="30" fill="#fff"/>
      <polygon points="153.6,159.8 192,70 320,70 358.4,159.8" fill="#fff"/>
      <polygon points="179.2,155.4 204.8,88 246.4,88 246.4,155.4" fill="#000"/>
      <polygon points="265.6,155.4 265.6,88 307.2,88 332.8,155.4" fill="#000"/>
      <circle cx="166.4" cy="247.6" r="48" fill="#fff"/>
      <circle cx="166.4" cy="247.6" r="21.6" fill="#000"/>
      <circle cx="345.6" cy="247.6" r="48" fill="#fff"/>
      <circle cx="345.6" cy="247.6" r="21.6" fill="#000"/>
      <!-- колесо -->
      <circle cx="160" cy="392" r="84" fill="#fff"/>
      <circle cx="160" cy="392" r="60.5" fill="#000"/>
      <g stroke="#fff" stroke-width="13.4" stroke-linecap="round">
        <line x1="160" y1="392" x2="160" y2="333"/>
        <line x1="160" y1="392" x2="216" y2="373.8"/>
        <line x1="160" y1="392" x2="194.5" y2="439.6"/>
        <line x1="160" y1="392" x2="125.5" y2="439.6"/>
        <line x1="160" y1="392" x2="104" y2="373.8"/>
      </g>
      <circle cx="160" cy="392" r="16.8" fill="#fff"/>
      <!-- ключ -->
      <g transform="rotate(-35 342 388)">
        <circle cx="290" cy="388" r="40.9" fill="#fff"/>
        <circle cx="290" cy="388" r="18.4" fill="#000"/>
        <rect x="318.6" y="375" width="133.9" height="26" rx="7.8" fill="#fff"/>
        <rect x="402.3" y="401" width="13" height="44.2" fill="#fff"/>
        <rect x="426.5" y="401" width="13" height="44.2" fill="#fff"/>
      </g>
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
