#!/usr/bin/env python3
"""Локальная примерка вёрстки на референсах. Никаких запросов или записей в каталог выпусков."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.card_layout import plan_grid, plan_layout, render_layout  # noqa: E402
from newsagent.channel import load, resolve_reference  # noqa: E402

# Условные команды. Эти заголовки и коллаж никогда не передаются генератору.
SAMPLES = (
    ("stadium", "fixture", "МАТЧ", "«Север» и «Юг» сыграют на новой арене", {}),
    ("pace", "result", "РЕЗУЛЬТАТ", "«Восток» выиграл дерби на выезде", {"score": "3 : 2"}),
    ("feature", "quote", "ЦИТАТА", "Капитан «Севера» о новом контракте",
     {"quote": "Здесь я дома", "attribution": "Иван Лесов"}),
    ("tactics", "infographic", "ТАБЛИЦА", "«Север» лидирует после трёх туров", {}),
)
TABLE = {
    "plain_grid": True, "data_complete": True, "subtype": "standings",
    "facts": ["Команда | И | В | Н | П | Очки", "Север | 3 | 2 | 1 | 0 | 7", "Восток | 3 | 2 | 0 | 1 | 6",
              "Запад | 3 | 1 | 0 | 2 | 3", "Юг | 3 | 0 | 1 | 2 | 1"],
}


def preview(dest: Path) -> None:
    if dest.suffix.lower() not in {".jpg", ".jpeg"} or any(
        dest.resolve().is_relative_to(ROOT / folder) for folder in ("assets", "profiles", "tmp/profile-references")
    ):
        raise ValueError("Сохраните обзор в JPEG отдельно от входных изображений")
    side, gap = 600, 18
    sheet = Image.new("RGB", (side * 2 + gap * 3,) * 2, "#080e0c")
    with TemporaryDirectory() as temp:
        base, card = Path(temp) / "base.png", Path(temp) / "sample.jpg"
        for i, (style, template, badge, title, facts) in enumerate(SAMPLES):
            if template == "result":
                mode = load().get("score", "standard")
                if mode == "points":
                    facts = {"score": "112 : 108"}
                elif mode == "none":
                    facts = {}
            style, reference = resolve_reference(style)
            layout = plan_layout(template, badge, title, facts)
            layout["reference_style"] = style
            if template == "infographic":
                layout["grid"] = plan_grid(TABLE, layout)
                if not layout["grid"]:
                    raise ValueError("Таблица не поместилась в макет")
            with Image.open(reference) as image:
                image.convert("RGB").resize((layout["side"],) * 2, Image.Resampling.LANCZOS).save(base)
            render_layout(base, card, layout)
            with Image.open(card) as image:
                pos = (gap + (i % 2) * (side + gap), gap + (i // 2) * (side + gap))
                sheet.paste(image.resize((side, side), Image.Resampling.LANCZOS), pos)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(dest, quality=96, subsampling=0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "tmp" / "reference-preview.jpg")
    args = parser.parse_args()
    preview(args.out)
    print(args.out)
