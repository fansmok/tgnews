"""Локальные образцы света без текста, людей, логотипов и привязки к виду спорта."""
from __future__ import annotations

import hashlib
import os
import random
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter

from newsagent.runtime import file_lock

SIZE = 1080
LOOKS = {
    "pace": "Динамичный боковой свет и тонкие диагональные блики на дальнем плане. Не размывай героя.",
    "feature": "Мягкий боковой свет, небольшая глубина резкости, редкие блики за героем.",
    "tactics": "Матовый тёмный фон в цветах канала, свет только по краю, центр ровный.",
}


def _paint(colors: dict, style: str, seed: str) -> Image.Image:
    rng = random.Random(seed)
    accent = ImageColor.getrgb(colors["yellow"])
    main = ImageColor.getrgb(colors["green"])
    panel = ImageColor.getrgb(colors["panel"])
    template = Image.new("RGB", (SIZE, SIZE), panel)
    # Рисуем свет на отдельном слое. Снизу остаются глубокие тени под заголовок.
    def glow(x, y, width, height, color, opacity):
        mask = Image.radial_gradient("L").point(lambda c: round((1 - c / 255) ** 2 * opacity))
        mask = mask.resize((width, height), Image.Resampling.BILINEAR)
        left, top = x - width // 2, y - height // 2
        template.paste(color, (left, top, left + width, top + height), mask)

    glow(430, 310, 2250, 1850, main, 245)
    glow(500, 1100, 2800, 1600, (4, 6, 12), 235)
    edge = style == "tactics"
    portrait = style == "feature"
    x, y = (1010, 60) if edge else (840, 230)
    glow(x, y, 1700, 1660, accent, 42 if edge else 135)
    glow(60, 550, 1100, 1660, main, 190)
    if portrait:
        glow(1050, 320, 900, 1900, accent, 145)
    else:
        streaks = Image.new("RGB", template.size)
        brush = ImageDraw.Draw(streaks)
        slope = .82 if style == "pace" else .39
        for offset in (0, 1):
            base = (80 if edge else 200) + slope * x + offset * (860 if edge else 365)
            for _ in range(28 if not edge else 6):
                at = base + rng.gauss(0, 38)
                start = rng.randint(-150, 1000)
                length = rng.randint(190, 1050)
                power = rng.uniform(.03, .36) * (.38 if edge else 1)
                color = tuple(round(c * power) for c in accent)
                brush.line((start, at - slope * start, start + length, at - slope * (start + length)),
                           fill=color, width=rng.choice((1, 2, 4, 10, 24)))
        for radius in (29, 5, 1):
            template = ImageChops.add(template, streaks.filter(ImageFilter.GaussianBlur(radius)))
    if not edge:
        # Несколько планов рассеянного света и мелкой взвеси.
        for count, radius, blur in ((65, 33, 10), (130, 8, 4), (900, 2, .7)):
            dots = Image.new("RGB", template.size)
            brush = ImageDraw.Draw(dots)
            for _ in range(count):
                px = rng.randrange(SIZE)
                py = rng.gauss(460 - px * .34, 120)
                if portrait and 200 < px < 810:
                    continue
                r = rng.uniform(.3, 1) * radius
                power = rng.uniform(.06, .55 if portrait or r < 4 else .25)
                color = tuple(round(c * power) for c in accent)
                brush.ellipse((px-r, py-r, px+r, py+r), fill=color)
            template = ImageChops.add(template, dots.filter(ImageFilter.GaussianBlur(blur)))
        glow(x, y, 760, 410, accent, 185)
        glow(x, y, 305, 124, (255, 252, 240), 185)
    grain = Image.frombytes("L", template.size, rng.randbytes(SIZE * SIZE)).point(lambda n: n // 32)
    return ImageChops.add(template, grain.convert("RGB"), offset=-4)


def materialize(directory: Path, colors: dict, style: str) -> Path:
    if style not in {"stadium", *LOOKS}:
        raise ValueError("Нет такого автоматического стиля")
    key = "|".join(("v1", style, colors["green"], colors["panel"], colors["yellow"]))
    seed = hashlib.sha256(key.encode()).hexdigest()[:16]
    path = directory / f"{style}-{seed}.jpg"
    with file_lock(path.with_suffix(".lock")):
        if not path.is_file():
            image = _paint(colors, style, seed)
            with NamedTemporaryFile(dir=directory, suffix=".jpg", delete=False) as tmp:
                image.save(tmp, format="JPEG", quality=95, subsampling=0)
            os.replace(tmp.name, path)
    return path
