#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.branding import (  # noqa: E402
    brand_spec,
    compose_infographic,
    crop_watermark,
    pick_template,
    pillow_footer,
)
from newsagent.flux import FluxUnavailable, build_prompt, render_card, translate_image  # noqa: E402
from newsagent.runtime import load_dotenv, parse_iso, read_json, repo_root, write_json  # noqa: E402
from newsagent.vision import is_infographic, numbers_of, same_numbers  # noqa: E402


def _facts(story: dict, copy: dict) -> dict:
    paragraphs = copy.get("paragraphs") or []
    summary = paragraphs[0] if paragraphs else (story.get("summary") or "")
    quote = copy.get("quote") or {}
    blob = " ".join(
        part
        for part in (
            copy.get("title") or "",
            summary,
            " ".join(copy.get("bold_spans") or []),
            story.get("title") or "",
        )
        if part
    )
    score = re.search(r"(\d{1,2})\s*[:–\-]\s*(\d{1,2})", blob)
    amount = re.search(r"(\d+(?:[\s\u00a0]\d+)?(?:[,.]\d+)?)\s*(млн|миллион\w*|€|евро|£|\$)", blob, re.I)
    clubs = [item.replace("-", " ").upper() for item in (story.get("clubs") or [])]
    when = ""
    if story.get("published_at"):
        when = parse_iso(story["published_at"]).strftime("%d.%m %H:%M")
    return {
        "summary": summary,
        "quote": quote.get("text") or "",
        "attribution": quote.get("author") or "",
        "home": clubs[0] if clubs else "",
        "away": clubs[1] if len(clubs) > 1 else "",
        "score": f"{score.group(1)} : {score.group(2)}" if score else "",
        "competition": " · ".join(story.get("competitions") or []),
        "when": when,
        "amount": f"{amount.group(1)} {amount.group(2)}" if amount else "",
        "stat_value": (copy.get("bold_spans") or [""])[0],
        "stat_label": summary,
    }


def translated_source(run_dir: Path, photo_file: str, kind: dict, force: bool) -> tuple[Path, dict]:
    """Перевод надписей через Kie и сверка цифр Gemini. Любое сомнение — остаётся оригинал."""
    original = run_dir / photo_file
    info: dict = {"translation": "not_needed"}
    if not kind.get("translate"):
        return original, info
    pairs = [item for item in kind.get("texts") or [] if item.get("src") and item.get("ru")]
    target = run_dir / "photo-ru.jpg"
    checked = run_dir / "photo-ru.json"
    try:
        if force or not target.exists():
            checked.unlink(missing_ok=True)
            plain = run_dir / "photo-src.jpg"
            with Image.open(original) as image:
                image.convert("RGB").save(plain, quality=95)
            info.update(translate_image(plain, pairs, target))
        if checked.exists():
            after = read_json(checked)["numbers"]
        else:
            after = numbers_of(target)
            write_json(checked, {"numbers": after})
    except Exception as exc:  # noqa: BLE001
        target.unlink(missing_ok=True)
        checked.unlink(missing_ok=True)
        return original, {"translation": "failed", "translation_error": str(exc)[:300]}
    before = [str(item) for item in kind.get("numbers") or []]
    if not same_numbers(before, after):
        return original, {
            **info,
            "translation": "rejected",
            "translation_error": "цифры на переводе не совпали с оригиналом",
            "numbers_before": before[:40],
            "numbers_after": after[:40],
        }
    return target, {**info, "translation": "ok", "pairs": len(pairs)}


def compose_infographic_card(run_dir: Path, story: dict, photo: dict, force: bool) -> int:
    kind = read_json(run_dir / "photo-kind.json") if (run_dir / "photo-kind.json").exists() else {}
    out = run_dir / "designed.jpg"
    design_path = run_dir / "design.json"
    fingerprint = hashlib.sha256((run_dir / photo["file"]).read_bytes())
    fingerprint.update(json.dumps(kind, sort_keys=True, ensure_ascii=False).encode())
    input_hash = fingerprint.hexdigest()
    if design_path.exists() and out.exists() and not force:
        previous = read_json(design_path)
        if previous.get("status") == "ok" and previous.get("input_hash") == input_hash:
            print(f"reused infographic {previous.get('width')}x{previous.get('height')}")
            return 0
    source_path, translation = translated_source(run_dir, photo["file"], kind, force)
    with Image.open(source_path) as opened:
        source = opened.convert("RGB")
    source = crop_watermark(source, str(kind.get("watermark") or "none"), float(kind.get("watermark_share") or 0))
    label = kind.get("label") or brand_spec()["templates"]["infographic"]["label"]
    image, meta = compose_infographic(source, label=label, footer=pillow_footer(story))
    image.save(out, quality=94, subsampling=0)
    with Image.open(run_dir / photo["file"]) as original:
        source_width, source_height = original.size
    meta.update(
        {
            "status": "ok",
            "engine": "infographic-frame",
            "file": "designed.jpg",
            "source_file": source_path.name,
            "source_width": source_width,
            "source_height": source_height,
            "input_hash": input_hash,
            "vision_engine": kind.get("engine"),
            **translation,
        }
    )
    write_json(design_path, meta)
    print(f"designed infographic {meta['width']}x{meta['height']} translation={translation['translation']}")
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    story = read_json(run_dir / "story.json")
    photo = read_json(run_dir / "photo.json")
    copy_path = run_dir / "copy.json"
    if not copy_path.exists():
        print("ERROR copy.json is required before design")
        return 1
    copy = read_json(copy_path)
    kind = read_json(run_dir / "photo-kind.json") if (run_dir / "photo-kind.json").exists() else {}
    # Рамка только у таблицы и рейтинга. Фото игрока и чужой постер всегда идут в новую карточку Kie.
    if story.get("visual") == "infographic" and is_infographic(kind):
        return compose_infographic_card(run_dir, story, photo, args.force)
    source = Image.open(run_dir / photo["file"])
    source_width, source_height = source.size
    template = pick_template(story, copy)
    design_path = run_dir / "design.json"
    if design_path.exists():
        previous_design = read_json(design_path)
        forced = str(previous_design.get("template") or "")
        same_story = previous_design.get("story_url") == story.get("url")
        if forced in brand_spec()["templates"] and same_story:
            template = forced
    headline = (copy.get("title") or story.get("title") or "").strip()
    footer = pillow_footer(story)
    facts = _facts(story, copy)
    out = run_dir / "designed.jpg"
    reference = repo_root() / "assets" / "brand" / "reference" / "channel-style.jpg"
    fingerprint = hashlib.sha256()
    fingerprint.update(json.dumps(story, sort_keys=True, ensure_ascii=False).encode())
    fingerprint.update(json.dumps(copy, sort_keys=True, ensure_ascii=False).encode())
    fingerprint.update(template.encode())
    fingerprint.update((run_dir / photo["file"]).read_bytes())
    if reference.exists():
        fingerprint.update(reference.read_bytes())
    input_hash = fingerprint.hexdigest()
    if design_path.exists() and out.exists() and not args.force:
        previous = read_json(design_path)
        if previous.get("status") == "ok" and previous.get("input_hash") == input_hash:
            print(f"reused {previous.get('engine', 'design')} template={template} 600x600")
            return 0
    meta = {
        "template": template,
        "story_url": story.get("url"),
        "size_id": "telegram-600",
        "width": 600,
        "height": 600,
        "scale": 1,
        "input_hash": input_hash,
    }
    try:
        if not reference.exists():
            raise FluxUnavailable("channel style reference is missing")
        flux = render_card(
            run_dir / photo["file"],
            reference,
            build_prompt(story, copy, template, facts),
            out,
        )
        meta["engine"] = flux["model"]
        meta["task_id"] = flux["task_id"]
        meta["resolution"] = flux["resolution"]
    except Exception as exc:  # noqa: BLE001
        # Чужой исходник не публикуем: слот возьмёт другую новость, а не старое фото канала.
        out.unlink(missing_ok=True)
        meta.update(
            {
                "status": "fail",
                "engine": "photo",
                "file": "",
                "flux_error": str(exc)[:300],
                "source_file": photo["file"],
                "source_width": source_width,
                "source_height": source_height,
            }
        )
        write_json(run_dir / "design.json", meta)
        print(f"DESIGN_FAILED {exc.__class__.__name__}")
        return 1
    meta.update(
        {
            "status": "ok",
            "file": "designed.jpg",
            "source_file": photo["file"],
            "source_width": source_width,
            "source_height": source_height,
        }
    )
    write_json(run_dir / "design.json", meta)
    print(f"designed {meta['size_id']} template={template} {meta['width']}x{meta['height']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
