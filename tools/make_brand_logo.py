#!/usr/bin/env python3
"""Генерирует фирменный логотип «Партфорт Автозапчасти» (SVG + PNG-иконки).

Знак: скруглённый квадрат в ржаво-коричневом градиенте, на фоне —
тормозной диск, поверх — два белых поршня.
Запуск: python3 tools/make_brand_logo.py
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
ICONS = ROOT / "www" / "icons"

# Ржавый металл (чуть-чуть ржавый, приглушённый)
RUST_LIGHT = (0xC2, 0x92, 0x6E)
RUST_DARK = (0x7A, 0x4F, 0x35)
# Сам тормозной диск — светлее, с тёплым ржавым оттенком
DISC_LIGHT = (0xE3, 0xD2, 0xC1)
DISC_DARK = (0x9A, 0x79, 0x62)
DISC_RING = (0x86, 0x60, 0x49)
DISC_HOLE = (0x5E, 0x3F, 0x2D)
WHITE = (255, 250, 244)


def _vgradient(n: int, c1: tuple[int, int, int], c2: tuple[int, int, int]) -> Image.Image:
    t = np.linspace(0.0, 1.0, n, dtype=np.float32)[:, None]
    a = np.array(c1, dtype=np.float32)[None, :]
    b = np.array(c2, dtype=np.float32)[None, :]
    col = (a * (1 - t) + b * t).astype(np.uint8)  # (n, 3)
    arr = np.repeat(col[:, None, :], n, axis=1)
    return Image.fromarray(arr, "RGB").convert("RGBA")


def _draw_piston(mask: Image.Image, X, cx: float, top: float, width: float, bottom: float) -> None:
    """Рисует силуэт поршня с шатуном в маске white (255 — фигура)."""
    d = ImageDraw.Draw(mask)
    hw = width / 2.0
    head_h = width * 0.66
    # головка поршня (скруглённый верх)
    d.rounded_rectangle([X(cx - hw), X(top), X(cx + hw), X(top + head_h)],
                        radius=int(width * 0.22 * (mask.size[0] / 512.0)),
                        fill=255)
    # юбка
    skirt_w = hw * 0.88
    skirt_top = top + head_h - 2
    skirt_bottom = bottom
    d.rounded_rectangle([X(cx - skirt_w), X(skirt_top), X(cx + skirt_w), X(skirt_bottom)],
                        radius=int(width * 0.14 * (mask.size[0] / 512.0)),
                        fill=255)
    # кольцевые канавки (вырезы)
    groove = max(2, int(width * 0.075 * (mask.size[0] / 512.0)))
    for gy in (top + head_h * 0.28, top + head_h * 0.52, top + head_h * 0.76):
        d.rectangle([X(cx - hw - 1), X(gy), X(cx + hw + 1), X(gy + width * 0.055)], fill=0)
    # отверстие под палец
    pin_y = skirt_top + (skirt_bottom - skirt_top) * 0.62
    pin_r = width * 0.17
    d.ellipse([X(cx - pin_r), X(pin_y - pin_r), X(cx + pin_r), X(pin_y + pin_r)], fill=0)
    # шатун
    rod_top = skirt_bottom - 4
    rod_bot = skirt_bottom + width * 0.78
    d.polygon([(X(cx - width * 0.16), X(rod_top)), (X(cx + width * 0.16), X(rod_top)),
               (X(cx + width * 0.11), X(rod_bot)), (X(cx - width * 0.11), X(rod_bot))], fill=255)
    # нижняя головка шатуна
    big_r = width * 0.19
    d.ellipse([X(cx - big_r), X(rod_bot - big_r * 0.55), X(cx + big_r), X(rod_bot + big_r * 1.45)], fill=255)
    d.ellipse([X(cx - big_r * 0.48), X(rod_bot + big_r * 0.32), X(cx + big_r * 0.48), X(rod_bot + big_r * 1.02)], fill=0)


def make_icon(size: int, *, maskable: bool = False) -> Image.Image:
    """Рендер иконки size×size с 4× сглаживанием."""
    ss = 4 if size <= 256 else 2
    n = size * ss
    k = (n / 512.0) * (0.80 if maskable else 1.0)

    def X(v: float) -> float:
        return n / 2 + (v - 256) * k

    rust = _vgradient(n, RUST_LIGHT, RUST_DARK)
    icon = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    if maskable:
        icon.alpha_composite(rust)
    else:
        mask = Image.new("L", (n, n), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, n - 1, n - 1],
                                               radius=int(round(116 * n / 512.0)), fill=255)
        icon.paste(rust, (0, 0), mask)

    # ---------- тормозной диск на фоне ----------
    disc_r = 202.0
    disc_layer = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    dmask = Image.new("L", (n, n), 0)
    ImageDraw.Draw(dmask).ellipse([X(256 - disc_r), X(256 - disc_r), X(256 + disc_r), X(256 + disc_r)], fill=255)
    disc_layer.paste(_vgradient(n, DISC_LIGHT, DISC_DARK), (0, 0), dmask)
    icon.alpha_composite(disc_layer)

    dd = ImageDraw.Draw(icon)
    lw = max(2, int(7 * k))
    # внешний обод и кольцевые проточки
    dd.ellipse([X(256 - disc_r + 4), X(256 - disc_r + 4), X(256 + disc_r - 4), X(256 + disc_r - 4)],
               outline=DISC_RING, width=lw)
    for rr in (174.0, 148.0):
        dd.ellipse([X(256 - rr), X(256 - rr), X(256 + rr), X(256 + rr)],
                   outline=DISC_RING, width=max(2, int(3.5 * k)))
    # перфорация диска (мелкие отверстия по окружности)
    holes_r = 184.0
    hole_rad = 5.2
    for i in range(16):
        a = math.radians(i * 22.5 + 11.25)
        hx, hy = 256 + math.cos(a) * holes_r, 256 + math.sin(a) * holes_r
        dd.ellipse([X(hx - hole_rad), X(hy - hole_rad), X(hx + hole_rad), X(hy + hole_rad)], fill=DISC_HOLE)
    # вентиляционные насечки между кольцами
    for i in range(10):
        a = math.radians(i * 36 + 18)
        x1, y1 = 256 + math.cos(a) * 72, 256 + math.sin(a) * 72
        x2, y2 = 256 + math.cos(a) * 140, 256 + math.sin(a) * 140
        dd.line([X(x1), X(y1), X(x2), X(y2)], fill=DISC_RING, width=max(2, int(3 * k)))
    # ступица и болты
    hub_r = 62.0
    dd.ellipse([X(256 - hub_r), X(256 - hub_r), X(256 + hub_r), X(256 + hub_r)], fill=(0xA9, 0x87, 0x6F, 255),
               outline=DISC_RING, width=max(2, int(4 * k)))
    for i in range(5):
        a = math.radians(i * 72 - 90)
        bx, by = 256 + math.cos(a) * 38, 256 + math.sin(a) * 38
        br = 8.0
        dd.ellipse([X(bx - br), X(by - br), X(bx + br), X(by + br)], fill=DISC_HOLE)

    # ---------- два поршня белым ----------
    white = Image.new("L", (n, n), 0)
    width = 86.0
    _draw_piston(white, X, 188.0, 92.0, width, 300.0)
    _draw_piston(white, X, 324.0, 92.0, width, 300.0)
    white_layer = Image.new("RGBA", (n, n), WHITE + (0,))
    white_layer.putalpha(white)
    icon.alpha_composite(white_layer)

    return icon.resize((size, size), Image.LANCZOS)


SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512" role="img" aria-label="Партфорт Автозапчасти">
  <defs>
    <linearGradient id="pf-rust" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#C2926E"/>
      <stop offset="1" stop-color="#7A4F35"/>
    </linearGradient>
    <linearGradient id="pf-disc" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#E3D2C1"/>
      <stop offset="1" stop-color="#9A7962"/>
    </linearGradient>
  </defs>
  <rect width="512" height="512" rx="116" fill="url(#pf-rust)"/>
  <!-- тормозной диск -->
  <circle cx="256" cy="256" r="202" fill="url(#pf-disc)"/>
  <circle cx="256" cy="256" r="198" fill="none" stroke="#866049" stroke-width="7"/>
  <circle cx="256" cy="256" r="174" fill="none" stroke="#866049" stroke-width="3.5"/>
  <circle cx="256" cy="256" r="148" fill="none" stroke="#866049" stroke-width="3.5"/>
  <g fill="#5E3F2D">
    <circle cx="436" cy="280" r="5.2"/><circle cx="425.6" cy="329" r="5.2"/>
    <circle cx="398.6" cy="372" r="5.2"/><circle cx="356" cy="401" r="5.2"/>
    <circle cx="307" cy="414" r="5.2"/><circle cx="256" cy="416" r="5.2"/>
    <circle cx="205" cy="414" r="5.2"/><circle cx="156" cy="401" r="5.2"/>
    <circle cx="113.4" cy="372" r="5.2"/><circle cx="86.4" cy="329" r="5.2"/>
    <circle cx="76" cy="280" r="5.2"/><circle cx="76" cy="232" r="5.2"/>
    <circle cx="86.4" cy="183" r="5.2"/><circle cx="113.4" cy="140" r="5.2"/>
    <circle cx="156" cy="111" r="5.2"/><circle cx="205" cy="98" r="5.2"/>
    <circle cx="256" cy="96" r="5.2"/><circle cx="307" cy="98" r="5.2"/>
    <circle cx="356" cy="111" r="5.2"/><circle cx="398.6" cy="140" r="5.2"/>
    <circle cx="425.6" cy="183" r="5.2"/><circle cx="436" cy="232" r="5.2"/>
  </g>
  <g stroke="#866049" stroke-width="3">
    <line x1="256" y1="184" x2="256" y2="140"/><line x1="317" y1="196" x2="345" y2="172"/>
    <line x1="340" y1="256" x2="384" y2="256"/><line x1="317" y1="316" x2="345" y2="340"/>
    <line x1="256" y1="328" x2="256" y2="372"/><line x1="195" y1="316" x2="167" y2="340"/>
    <line x1="172" y1="256" x2="128" y2="256"/><line x1="195" y1="196" x2="167" y2="172"/>
  </g>
  <circle cx="256" cy="256" r="62" fill="#A9876F" stroke="#866049" stroke-width="4"/>
  <g fill="#5E3F2D">
    <circle cx="256" cy="218" r="8"/><circle cx="292.1" cy="243.8" r="8"/>
    <circle cx="278.3" cy="286.2" r="8"/><circle cx="233.7" cy="286.2" r="8"/>
    <circle cx="219.9" cy="243.8" r="8"/>
  </g>
  <!-- два поршня -->
  <g fill="#FFFAF4">
    <!-- левый поршень -->
    <rect x="145" y="92" width="86" height="57" rx="19"/>
    <rect x="149.2" y="145" width="77.6" height="155" rx="12"/>
    <rect x="138" y="140" width="100" height="5" fill="#7A4F35"/>
    <rect x="138" y="160" width="100" height="5" fill="#7A4F35"/>
    <rect x="138" y="180" width="100" height="5" fill="#7A4F35"/>
    <circle cx="188" cy="243" r="14.6" fill="#7A4F35"/>
    <polygon points="174.2,296 201.8,296 197.5,367 178.5,367"/>
    <circle cx="188" cy="377" r="16.3"/>
    <circle cx="188" cy="382" r="8" fill="#7A4F35"/>
    <!-- правый поршень -->
    <rect x="281" y="92" width="86" height="57" rx="19"/>
    <rect x="285.2" y="145" width="77.6" height="155" rx="12"/>
    <rect x="274" y="140" width="100" height="5" fill="#7A4F35"/>
    <rect x="274" y="160" width="100" height="5" fill="#7A4F35"/>
    <rect x="274" y="180" width="100" height="5" fill="#7A4F35"/>
    <circle cx="324" cy="243" r="14.6" fill="#7A4F35"/>
    <polygon points="310.2,296 337.8,296 333.5,367 314.5,367"/>
    <circle cx="324" cy="377" r="16.3"/>
    <circle cx="324" cy="382" r="8" fill="#7A4F35"/>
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

    preview = ROOT / "state" / "brand-logo-preview.png"
    if preview.parent.exists():
        make_icon(512).save(preview)
        print("saved", preview)


if __name__ == "__main__":
    main()
