#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

from PIL import Image, ImageStat

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.card_layout import check_layout  # noqa: E402
from newsagent.branding import boxes_overlap  # noqa: E402
from newsagent.runtime import read_json, write_json  # noqa: E402


def review(run_dir: Path) -> dict:
    design = read_json(run_dir / "design.json")
    try:
        with Image.open(run_dir / design["file"]) as source:
            image = source.convert("RGB")
    except (KeyError, OSError, ValueError, Image.DecompressionBombError):
        return {"verdict": "REWORK", "target": "fn-design", "issues": ["файл изображения повреждён"]}
    issues = []
    if max(ImageStat.Stat(image).stddev) < 3:
        issues.append("пустая картинка")
    width, height = image.size
    if (width, height) != (design.get("width"), design.get("height")):
        issues.append("file size does not match design.json")
    if design.get("render_mode") == "full_ai":
        if design.get("card_hash") != hashlib.sha256((run_dir / design["file"]).read_bytes()).hexdigest():
            issues.append("изменился файл готовой обложки")
        if not all(design.get(key) for key in ("headline", "badge", "footer", "copy_key", "scene")):
            issues.append("неполное задание для сверки надписей")
    slots = design.get("slots") or {}
    if not isinstance(slots, dict) or any(
        not isinstance(box, list) or len(box) != 4 or not all(isinstance(n, int) for n in box)
        for box in slots.values()
    ):
        return {"verdict": "REWORK", "target": "fn-design", "issues": ["ошибка на обложке: координаты блоков"]}

    if design.get("layout_version"):
        try:
            check_layout({"side": width, "slots": slots})
            block = "board" if design.get("template") == "infographic" else "hero"
            if not {"badge", "headline", "footer", block} <= slots.keys():
                raise ValueError("неполный набор блоков обложки")
            x, y, w, h = slots[block]
            if max(ImageStat.Stat(image.crop((x, y, x + w, y + h))).stddev) < 3:
                issues.append("пустая картинка под оформлением")
        except (TypeError, ValueError) as exc:
            issues.append(f"ошибка на обложке: {exc}")
    for name, box in slots.items():
        x, y, w, h = box
        if w < 8 or h < 8:
            issues.append(f"{name} is too small")
        if x < 0 or y < 0 or x + w > width + 1 or y + h > height + 1:
            issues.append(f"{name} leaves the frame")
    if "badge" in slots and "logo" in slots and boxes_overlap(slots["badge"], slots["logo"]):
        issues.append("badge overlaps the logo")
    if "headline" in slots and "logo" in slots and boxes_overlap(slots["headline"], slots["logo"]):
        issues.append("headline overlaps the logo")
    if "headline" in slots and "footer" in slots and boxes_overlap(slots["headline"], slots["footer"]):
        issues.append("footer overlaps the headline")
    photo = slots.get("photo")
    if design.get("template") == "infographic":
        photo = None
        if not design.get("source_width") or not design.get("source_height"):
            issues.append("infographic source size is unknown")
    if photo:
        cx = photo[0] + photo[2] // 2
        cy = photo[1] + int(photo[3] * 0.35)
        pixel = image.getpixel((min(cx, width - 1), min(cy, height - 1)))
        if pixel[1] > 80 and pixel[0] < 40 and pixel[2] < 40:
            issues.append("photo window looks empty")
    verdict = "PASS" if not issues else "REWORK"
    return {"verdict": verdict, "target": "" if verdict == "PASS" else "fn-design", "issues": issues}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    payload = review(run_dir)
    write_json(run_dir / "photo-review.json", payload)
    print(f"photo_review={payload['verdict']}")
    return 0 if payload["verdict"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
