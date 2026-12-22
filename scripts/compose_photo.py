#!/usr/bin/env python3
"""Собирает обложку один раз. Новая подпись не открывает вторую задачу Kie."""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

import httpx
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.art import card_facts  # noqa: E402
from newsagent.branding import badge_label, infographic_side, pick_template  # noqa: E402
from newsagent.channel import reference_image  # noqa: E402
from newsagent.flux import (  # noqa: E402
    FluxUnavailable, build_prompt, infographic_prompt, load_model, non_retryable_error, render_card, render_infographic,
)
from newsagent.runtime import file_lock, load_dotenv, read_json, write_json  # noqa: E402
from newsagent.vision import board_error, is_infographic, label_for, numbers_of, ordered_numbers, read_board  # noqa: E402


def _error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPError):
        return type(exc).__name__
    return (str(exc) or type(exc).__name__)[:300]


def compose(run_dir: Path) -> int:
    story = read_json(run_dir / "story.json")
    photo = read_json(run_dir / "photo.json")
    copy = read_json(run_dir / "copy.json")
    kind_path = run_dir / "photo-kind.json"
    kind = read_json(kind_path) if kind_path.exists() else {}
    src = run_dir / photo["file"]
    out = run_dir / "designed.jpg"
    design_path = run_dir / "design.json"
    source_hash = hashlib.sha256(src.read_bytes()).hexdigest()
    if design_path.exists():
        previous = read_json(design_path)
        same = previous.get("story_url") == story.get("url") and previous.get("source_hash", source_hash) == source_hash
        if not same:
            print("DESIGN_FAILED source changed, use a fresh run")
            return 1
        if previous.get("status") == "ok" and out.is_file():
            print(f"reused {previous.get('engine')} template={previous.get('template')}")
            return 0
        if previous.get("status") == "fail":
            print(f"DESIGN_FAILED {previous.get('flux_error') or 'already failed'}")
            return 1

    with Image.open(src) as original:
        width, height = original.size
    spec = load_model(run_dir, str(story.get("url") or run_dir.name))
    headline = (copy.get("title") or story.get("title") or "").strip()
    template = "infographic" if is_infographic(kind) else pick_template(story, copy)
    board = template == "infographic"
    side = infographic_side() if board else 600
    meta = {
        "story_url": story.get("url"), "source_file": photo["file"], "source_hash": source_hash,
        "source_width": width, "source_height": height,
        "template": template, "width": side, "height": side,
        "size_id": "telegram-infographic" if board else "telegram-600",
        "engine": spec["id"], "headline": headline,
        "badge": label_for(kind) if board else badge_label(story, copy, template),
    }

    def fail(reason: str) -> int:
        out.unlink(missing_ok=True)
        write_json(design_path, {**meta, "status": "fail", "file": "", "flux_error": reason})
        print(f"DESIGN_FAILED {reason}")
        return 1

    def original_photo(reason: str) -> int:
        # Единственное исключение из перерисовки — недоступность генератора.
        out.write_bytes(src.read_bytes())
        write_json(design_path, {
            **meta, "engine": "photo", "fallback": "source", "status": "ok",
            "file": out.name, "width": width, "height": height, "flux_error": reason,
        })
        print(f"SOURCE_PHOTO {width}x{height}")
        return 0

    if kind.get("source_hash", source_hash) != source_hash:
        return fail("распознавание относится к другому изображению")
    if board:
        meta.update(subtype=kind.get("subtype"), numbers_ok=False)
        # У старых прогонов до появления построчного OCR есть только список чисел.
        if "data_complete" not in kind and not kind.get("numbers"):
            if not os.environ.get("KIE_API_KEY", "").strip():
                return original_photo("KIE_API_KEY is empty")
            try:
                kind.update(read_board(src))
            except Exception as exc:
                return fail(f"исходник не прочитан: {_error(exc)}")
            write_json(kind_path, kind)
        if "data_complete" in kind and (not kind["data_complete"] or not kind.get("facts")):
            if not os.environ.get("KIE_API_KEY", "").strip():
                return original_photo("KIE_API_KEY is empty")
            return fail("исходная таблица прочитана не полностью")
        meta["numbers_before"] = kind.get("numbers") or []
        prompt = infographic_prompt(kind, headline)
    else:
        prompt = build_prompt(story, copy, template, card_facts(story, copy))
    if len(prompt) > 20000:
        return fail("промпт не помещается целиком, обрезать данные нельзя")
    meta["input_hash"] = hashlib.sha256((source_hash + spec["id"] + prompt).encode()).hexdigest()
    (run_dir / "design-prompt.txt").write_text(prompt, encoding="utf-8")
    reference = reference_image()
    try:
        if not reference.is_file():
            raise FluxUnavailable("channel style reference is missing")
        if board:
            flux = render_infographic(src, reference, prompt, out, side, model=spec)
        else:
            flux = render_card(src, reference, prompt, out, model=spec)
        if not out.is_file():
            return fail("генератор вернул результат без файла")
    except Exception as exc:
        if isinstance(exc, (FluxUnavailable, httpx.HTTPError)) or non_retryable_error(str(exc)):
            return original_photo(_error(exc))
        return fail(_error(exc))

    meta.update(engine=flux["model"], model_label=flux.get("model_label") or spec["label"],
                task_id=flux["task_id"], resolution=flux.get("resolution", "1K"))
    if board:
        # Если Kie уже ответила, ошибка сверки никогда не разрешает исходник.
        try:
            if "data_complete" in kind:
                after = read_board(out)
                error = board_error(kind, after)
                meta.update(numbers_after=after["numbers"], rows_ok=not error, rows=len(kind["facts"]))
            else:
                numbers = numbers_of(out)
                meta.update(numbers_after=numbers, verification="legacy_numbers")
                error = "" if ordered_numbers(meta["numbers_before"], numbers) else "цифры не совпали с исходником"
        except Exception as exc:
            return fail(f"не удалось проверить данные: {_error(exc)}")
        if error:
            return fail(error)
        meta["numbers_ok"] = True
    write_json(design_path, {**meta, "status": "ok", "file": out.name})
    print(f"designed template={template} {side}x{side}")
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--force", action="store_true", help="для совместимости, не разрешает повторную оплату")
    run_dir = parser.parse_args().run_dir
    if not (run_dir / "copy.json").exists():
        print("ERROR copy.json is required before design")
        return 1
    with file_lock(run_dir / ".compose.lock"):
        return compose(run_dir)


if __name__ == "__main__":
    raise SystemExit(main())
