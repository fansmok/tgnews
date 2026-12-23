"""Локальная проба палитры и проверка старых макетов. Не рисует на публикуемых карточках."""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from itertools import combinations
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageStat

from newsagent.branding import boxes_overlap, brand_spec, infographic_side
from newsagent.channel import footer, visual
from newsagent.runtime import repo_root

# Удерживаем на одной строке короткие предлоги, счёт, валюту и единицу измерения.
_JOIN = re.compile(r"^(?:в|к|с|у|о|от|до|за|по|из|на|для|об|во|со|и|а|не|но|—|[€$£])$", re.I)
_UNIT = re.compile(r"^(?:млн|млрд|тыс|евро|руб\w*|фунт\w*|доллар\w*|гол\w*|очк\w*|матч\w*|%|[€£$₽])\W*$", re.I)


def copy_key(copy: dict) -> str:
    fields = {k: copy.get(k) for k in ("title", "paragraphs", "quote")}
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@lru_cache(maxsize=128)
def _font(path: str, size: int):
    return ImageFont.truetype(path, size)


@lru_cache(maxsize=1024)
def _has_glyph(path: str, char: str) -> bool:
    # FreeType заменяет неизвестную букву прямоугольником, ширина при этом остаётся допустимой.
    face = _font(path, 32)
    return bytes(face.getmask(char)) != bytes(face.getmask(chr(0x10FFFF)))


def _words(text: str) -> list[str]:
    chunks = []
    for word in text.split():
        prev = chunks[-1].split()[-1] if chunks else ""
        if chunks and (_JOIN.fullmatch(prev) or word in {"—", ":", "–"} or prev in {":", "–"}
                       or (_UNIT.match(word) and re.search(r"\d", chunks[-1]))
                       or (prev.isdigit() and re.fullmatch(r"\d{3}", word))):
            chunks[-1] += " " + word
        else:
            chunks.append(word)
    return chunks


def _lines(words: list[str], font, width: int, limit: int) -> list[str]:
    """Равномерные строки без разрыва слов и одинокой короткой строки в конце."""
    @lru_cache(None)
    def measure(line):
        box = font.getbbox(line)
        return box[2] - box[0]

    @lru_cache(None)
    def split(start, left):
        if start == len(words):
            return 0, []
        if not left:
            return None
        best = None
        for end in range(start + 1, len(words) + 1):
            line = " ".join(words[start:end])
            slack = width - measure(line)
            if slack < 0:
                break
            rest = split(end, left - 1)
            if rest is not None:
                cost = slack**2 + rest[0]
                if best is None or cost < best[0]:
                    best = cost, [line, *rest[1]]
        return best
    result = split(0, limit)
    return result[1] if result else []


def _fit(text, path, width, height, max_lines, largest, smallest):
    if not all(_has_glyph(path, char) for char in set(text) if not char.isspace()):
        raise ValueError("шрифт канала не содержит символ из надписи")
    words = _words(text)
    candidate = None
    for size in range(largest, smallest - 1, -1):
        if candidate and size < candidate["size"] * .9:
            break
        face = _font(path, size * 2)
        leading = round(size * 1.18)
        lines = _lines(words, face, width * 2, min(max_lines, height // leading))
        if lines:
            boxes = [face.getbbox(line) for line in lines]
            top, bottom = min(b[1] for b in boxes), max(b[3] for b in boxes)
            if bottom - top <= leading * 2:
                block = {"lines": lines, "size": size, "leading": leading, "height": len(lines) * leading}
                # Если есть короткая строка, проверяем, можно ли убрать её ценой до 10% кегля.
                if len(lines) == 1 or (candidate and len(lines) < len(candidate["lines"])):
                    return block
                if min(b[2] - b[0] for b in boxes) >= width:
                    return block
                if candidate is None:
                    candidate = block
    if candidate:
        return candidate
    raise ValueError("текст не помещается без обрезки или мелкого шрифта")


def _extra(template: str, facts: dict, title: str) -> tuple[str, str]:
    if template == "quote":
        quote = " ".join(str(facts.get("quote") or "").split()).strip("«»")
        author = " ".join(str(facts.get("attribution") or "").split())
        if quote and author and quote.casefold() not in title.casefold() and len(quote + author + title) <= 110:
            return f"«{quote}» — {author}", ""
        return "", ""
    field = {"result": "score", "transfer": "amount", "stats": "stat_value"}.get(template)
    value = str(facts.get(field) or "") if field else ""
    if not value:
        return "", ""
    # Счёт в заголовке может быть напечатан с другим тире или без пробелов.
    pattern = re.escape(value).replace(r"\ ", r"\s*").replace(":", "[:–-]")
    same = re.search(r"(?<!\d)" + pattern + r"(?!\d)", title, re.I)
    if same:
        return "", same[0]
    if re.search(r"\d", title) or template == "stats":
        return "", ""
    return value, ""


def plan_layout(template: str, badge: str, headline: str, facts: dict, *, min_top: int = 0) -> dict:
    board = template == "infographic"
    side = infographic_side() if board else 600
    spec = brand_spec()
    fonts = {role: str(repo_root() / path) for role, path in spec["fonts"].items()}
    unit = side / 600

    def px(n):
        return round(n * unit)

    left, width = px(32), side - 2 * px(32)
    headline = " ".join(headline.split())
    if not headline or len(headline) > 120 or not badge.strip() or not footer().strip():
        raise ValueError("некорректный заголовок, бейдж или подпись")
    slots, type_blocks = {}, {}

    def chip(name, text, y, height, size, pad):
        block = _fit(text, fonts["bold"], width - 2 * pad, height, 1, size, px(12))
        face = _font(fonts["bold"], block["size"])
        box = face.getbbox(text)
        w = box[2] - box[0] + pad * 2
        slots[name] = [left if name == "badge" else (side - w) // 2, y, w, height]
        type_blocks[name] = {**block, "font": "bold", "center": True}

    chip("footer", footer(), px(549), px(29), px(15), px(17))
    extra, accent = _extra(template, facts, headline)
    if board:
        # Положение области данных фиксировано при любых правках заголовка.
        chip("badge", badge, px(19), px(21), px(14), px(11))
        head = _fit(headline, fonts["display"], width, px(60), 3, px(28), px(14))
        slots["headline"] = [left, px(44) + (px(60) - head["height"]) // 2, width, head["height"]]
        slots["board"] = [px(16), px(108), side - 2 * px(16), px(432)]
        accent = ""
    else:
        ceiling = max(300, min_top)
        bottom = 532
        extra_block = None
        if extra and template == "quote":
            try:
                extra_block = _fit(extra, fonts["bold"], width, 54, 2, 22, 17)
            except ValueError:
                extra_block = None

        def fit_head(end):
            return _fit(headline, fonts["display"], width, end - ceiling - 41, 5, 43, 21)

        try:
            head = fit_head(bottom - extra_block["height"] - 8 if extra_block else bottom)
        except ValueError:
            if not extra_block:
                raise
            extra_block = None
            head = fit_head(bottom)
        if extra_block:
            bottom -= extra_block["height"]
            slots["detail"] = [left, bottom, width, extra_block["height"]]
            type_blocks["detail"] = {**extra_block, "font": "bold"}
            bottom -= 8
        top = bottom - head["height"]
        slots["headline"] = [left, top, width, head["height"]]
        chip("badge", badge, top - 41, 31, 17, 14)
        if extra and template in {"result", "transfer"}:
            start = left + slots["badge"][2] + 36
            available = left + width - start
            try:
                detail = _fit(extra, fonts["display"], available, 41, 1, 34, 18)
            except ValueError:
                pass  # Сумма остаётся в подписи, если не входит целиком.
            else:
                slots["badge"][1] += 5
                slots["detail"] = [start, top - 41, available, 41]
                type_blocks["detail"] = {**detail, "font": "display", "right": True}
        # Небольшой резерв под правку короткого заголовка без сдвига лица под плашку.
        slots["hero"] = [20, 20, side - 40, min(370, top - 41) - 20 - 14]
    type_blocks["headline"] = {**head, "font": "display", "accent": accent}
    result = {"side": side, "slots": slots, "type": type_blocks,
              "badge_style": spec["templates"].get(template, {}).get("badge", "news")}
    check_layout(result)
    return result


def check_layout(layout: dict) -> None:
    side, slots = layout["side"], layout["slots"]
    for key, (x, y, w, h) in slots.items():
        margin = round(side * 0.023)
        if min(x, y, side - x - w, side - y - h) < margin or min(w, h) < 8:
            raise ValueError(f"{key} выходит за рамку")
    for a, b in combinations(slots, 2):
        if boxes_overlap(slots[a], slots[b]):
            raise ValueError(f"перекрытие блоков {a} и {b}")


def plan_grid(kind: dict, layout: dict) -> dict | None:
    """Только однородная таблица с шапкой. Семантические цвета, лица и связи остаются у модели."""
    if kind.get("plain_grid") is not True or not kind.get("data_complete") or kind.get("subtype") not in {
        "standings", "ranking", "market", "results", "fixtures", "comparison", "stats", "list",
    }:
        return None
    rows = [[cell.strip() for cell in row.split("|")] for row in kind["facts"]]
    if not 2 <= len(rows) <= 22 or not 2 <= len(rows[0]) <= 10:
        return None
    if any(len(row) != len(rows[0]) or not all(row) for row in rows):
        return None
    _, _, _, height = layout["slots"]["board"]
    left, _, width, _ = layout["slots"]["headline"]
    step = min(122, (height - 44) // len(rows))
    gap = 20
    path = str(repo_root() / brand_spec()["fonts"]["bold"])
    if not all(_has_glyph(path, char) for char in set("".join(kind["facts"]))):
        return None
    columns = list(zip(*rows))
    for size in range(min(40, int(step * .68)), 21, -1):
        face = _font(path, size * 2)
        boxes = [[face.getbbox(cell) for cell in col] for col in columns]
        widths = [max((b[2] - b[0] + 1) // 2 for b in col) for col in boxes]
        spare = width - sum(widths) - gap * (len(widths) + 1)
        top = min(b[1] for col in boxes for b in col)
        bottom = max(b[3] for col in boxes for b in col)
        if spare >= 0 and bottom - top <= 2 * (step - 6):
            # Свободное место распределяем между колонками. Числа выравниваются по правому краю.
            coords = []
            x = left + gap
            for i, col in enumerate(columns):
                coords.append(x + round(i * spare / (len(columns) - 1)))
                x += widths[i] + gap
            numeric = [all(re.search(r"\d", cell) for cell in col[1:]) for col in columns]
            return {"rows": rows, "x": coords, "widths": widths, "right": numeric,
                    "step": step, "size": size, "offset": step - (bottom + top) // 2}
    return None


def _draw_grid(draw, layout: dict, spec: dict) -> None:
    grid = layout["grid"]
    colors = spec["colors"]
    face = _font(str(repo_root() / spec["fonts"]["bold"]), 2 * grid["size"])
    left, _, width, _ = layout["slots"]["headline"]
    _, y, _, height = layout["slots"]["board"]
    rows, step = grid["rows"], 2 * grid["step"]
    y = 2 * y + height - len(rows) * grid["step"]
    left, right = 2 * left, 2 * (left + width)
    for i, row in enumerate(rows):
        fill = colors["green"] if i == 0 else colors["panel"] if i % 2 else colors["black"]
        draw.rectangle((left, y, right, y + step - 1), fill=(*ImageColor.getrgb(fill), 244))
        if i == 0:
            draw.line((left, y + step - 3, right, y + step - 3), fill=colors["yellow"], width=4)
        for j, cell in enumerate(row):
            bx, _, ex, _ = face.getbbox(cell)
            tx = 2 * grid["x"][j] - bx
            if grid["right"][j]:
                tx += 2 * grid["widths"][j] - (ex - bx)
            points = rows[0][j].casefold().strip(".") in {"очки", "очк", "о", "pts"}
            ink = colors["yellow"] if i and points else colors["white"]
            draw.text((tx, y + grid["offset"]), cell, font=face, fill=ink)
        y += step


def _background(image: Image.Image, layout: dict, panel: str, dark: str) -> None:
    """Плавная подложка для фото. У графики вся область данных остаётся нетронутой."""
    slots, size = layout["slots"], layout["side"]
    start, end = ImageColor.getrgb(panel), ImageColor.getrgb(dark)
    if layout.get("reference_style") == "feature":
        start = tuple((a + 2 * b) // 3 for a, b in zip(start, end))
    strip = Image.new("RGBA", (1, size))
    for y in range(size):
        if "board" in slots:
            _, top, _, h = slots["board"]
            alpha = 0 if top <= y < top + h else 255
            if layout.get("grid"):
                alpha = round(230 * max(0, 1 - min(y, size - y) / (size * .32)))
            mix = min(1.0, 0.32 + y / size)
        else:
            badge_y = slots["badge"][1]
            t = max(0.0, min(1.0, (y - badge_y + 63) / 76))
            alpha = round(255 * t * t * (3 - 2 * t))
            mix = max(0, (y - badge_y) / (size - badge_y))
        rgb = tuple(round(a + (b - a) * mix) for a, b in zip(start, end))
        strip.putpixel((0, y), (*rgb, alpha))
    image.alpha_composite(strip.resize(image.size))


def _frame(draw, layout: dict, scale: int, gold: str, yellow: str) -> None:
    """Меняем графические акценты в полях, оставляя окно сюжета и данные свободными."""
    side = scale * layout["side"]
    slots = layout["slots"]
    style = layout.get("reference_style", "stadium")
    edge = round(layout["side"] * .018) * scale
    far = side - edge - 1
    stroke = max(2, round(side * .002))
    radius = edge * 2 if style == "feature" else edge
    if "hero" in slots:
        draw.rounded_rectangle((edge - 2, edge - 2, far + 2, far + 2), radius=radius + 2,
                               outline=(0, 0, 0, 95), width=stroke + 4)
    draw.rounded_rectangle((edge, edge, far, far), radius=radius, outline=gold, width=stroke)
    if style == "pace":
        # Диагональные засечки на противоположных сторонах рамки.
        for i, width in enumerate((22, 8, 4)):
            x = edge + scale * (18, 44, 56)[i]
            for shift, sign in ((0, 1), (side - 1, -1)):
                points = [(shift + sign * (x + dx * scale), shift + sign * (edge + dy * scale))
                          for dx, dy in ((0, 5), (8, -5), (8 + width, -5), (width, 5))]
                draw.polygon(points, fill=yellow)
    elif style == "feature":
        # Парный кант, как на воротнике формы.
        for dx in (18, 21):
            x = dx * scale
            draw.line((x, slots["headline"][1] * scale, x, 532 * scale), fill=gold, width=scale)
        inset = edge + 5 * scale
        draw.arc((far - 2 * radius - 5 * scale, inset, far - 5 * scale, inset + 2 * radius),
                 270, 360, fill=gold, width=stroke)
    elif style == "tactics":
        # Ритм разметки только в шапке. Не добавляем метки в саму область данных.
        x, y, w, h = (n * scale for n in slots["badge"])
        for i in range(13):
            right = side - x - i * edge // 2
            if right < x + w + edge:
                break
            length = h // 2 if i % 4 == 0 else h // 4
            draw.line((right, y + h - length, right, y + h), fill=yellow if i % 4 == 0 else gold, width=stroke)
    else:
        for x, dx in ((edge, 1), (far, -1)):
            for y in (edge, far):
                draw.line((x + dx * edge, y, x + dx * edge * 3, y), fill=yellow, width=stroke * 2)


def render_layout(base: Path, dest: Path, layout: dict) -> None:
    """На входе только готовая генерация. Оригинал при недоступности Kie сюда не передаётся."""
    check_layout(layout)
    spec = brand_spec()
    colors = spec["colors"]
    size, slots = layout["side"], layout["slots"]
    with Image.open(base) as src:
        if src.size != (size, size):
            raise ValueError("неверный размер основы")
        canvas = src.convert("RGBA")
        x, y, w, h = slots.get("board") or slots["hero"]
        if not layout.get("grid") and max(ImageStat.Stat(src.crop((x, y, x + w, y + h))).stddev) < 3:
            raise ValueError("пустая картинка под оформлением")
    _background(canvas, layout, colors["panel"], colors["black"])
    scale = 2
    layer = Image.new("RGBA", (size * scale,) * 2)
    draw = ImageDraw.Draw(layer)
    if layout.get("grid"):
        _draw_grid(draw, layout, spec)
    gold, yellow = visual()["footer_color"], colors["yellow"]
    _frame(draw, layout, scale, gold, yellow)

    style = layout["badge_style"]
    bg, ink = {
        "transfer": (colors["black"], colors["white"]),
        "insider": (colors["green"], colors["white"]),
        "urgent": (colors["red"], colors["white"]),
        "news": (yellow, colors["black"]),
    }[style]
    for key, block in layout["type"].items():
        x, y, w, h = [n * scale for n in slots[key]]
        face = _font(str(repo_root() / spec["fonts"][block["font"]]), block["size"] * scale)
        color = colors["white"]
        if key in {"badge", "footer"}:
            bottom = key == "footer"
            color = gold if bottom else ink
            variant = layout.get("reference_style")
            outline = gold if bottom or style == "transfer" else None
            if variant == "pace" and not bottom:
                cut = 9 * scale
                draw.polygon([(x, y), (x + w, y), (x + w - cut, y + h), (x, y + h)],
                             fill=bg, outline=outline, width=scale)
            else:
                radius = h // 2 if bottom or variant == "feature" else h // 8 if variant == "tactics" else h // 5
                draw.rounded_rectangle((x, y, x + w - 1, y + h - 1), radius=radius,
                                       fill=colors["black"] if bottom else bg, outline=outline, width=scale)
            if bottom:
                for pos, sign in ((x, -1), (x + w, 1)):
                    draw.line((pos + sign * h // 3, y + h // 2, pos + sign * h, y + h // 2), fill=gold, width=scale)
        elif key == "detail":
            color = yellow
        step = scale * block["leading"]
        boxes = [face.getbbox(line) for line in block["lines"]]
        offset = (step - max(b[3] for b in boxes) - min(b[1] for b in boxes)) // 2
        for index, line in enumerate(block["lines"]):
            bx, by, ex, ey = boxes[index]
            if ex - bx > w or ey - by > step:
                raise ValueError(f"строка не входит в блок {key}")
            tx = x - bx + ((w - ex + bx) // 2 if block.get("center") else 0)
            if block.get("right"):
                tx = x + w - ex
                mid = y + h // 2
                draw.line((x - 18 * scale, mid, tx - 16 * scale, mid), fill=gold, width=scale)
            ty = y + (h - step * len(block["lines"])) // 2 + index * step + offset
            draw.text((tx, ty), line, font=face, fill=color)
            accent = block.get("accent")
            if accent and accent in line:
                off = face.getlength(line.partition(accent)[0])
                draw.text((tx + off, ty), accent, font=face, fill=yellow)
    canvas.alpha_composite(layer.resize(canvas.size, Image.Resampling.LANCZOS))
    temp = dest.with_suffix(".part.jpg")
    canvas.convert("RGB").save(temp, quality=96, subsampling=0)
    temp.replace(dest)
