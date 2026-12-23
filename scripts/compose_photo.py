#!/usr/bin/env python3
"""Собирает обложку один раз. Новая подпись не открывает вторую задачу Kie."""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

import httpx
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.art import card_facts, prompt_profile, reference_style  # noqa: E402
from newsagent.card_layout import copy_key, plan_grid, plan_layout, render_layout  # noqa: E402
from newsagent.branding import badge_label, infographic_side, pick_template  # noqa: E402
from newsagent.channel import resolve_reference  # noqa: E402
from newsagent.flux import (  # noqa: E402
    FluxUnavailable, build_prompt, infographic_prompt, load_model, non_retryable_error, render_card, render_infographic,
)
from newsagent.runtime import file_lock, load_dotenv, read_json, write_json  # noqa: E402
from newsagent.vision import board_error, is_infographic, label_for, read_board  # noqa: E402


def _error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPError):
        return type(exc).__name__
    return (str(exc) or type(exc).__name__)[:300]


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _data_hash(path: Path, layout: dict) -> str:
    x, y, w, h = layout["slots"]["board"]
    with Image.open(path) as image:
        return hashlib.sha256(image.crop((x, y, x + w, y + h)).tobytes()).hexdigest()


def _overlay(run_dir: Path, layout: dict, copy: dict, meta: dict) -> None:
    base, out = run_dir / "design-base.jpg", run_dir / "designed.jpg"
    candidate = run_dir / "design-preview.jpg"
    try:
        render_layout(base, candidate, layout)
        if "board" in layout["slots"]:
            digest = _data_hash(candidate, layout)
            if meta.get("data_hash", digest) != digest:
                raise ValueError("при перевёрстке изменилась область данных")
            meta["data_hash"] = digest
        candidate.replace(out)
    finally:
        candidate.unlink(missing_ok=True)
    meta.update(layout_version=1, slots=layout["slots"], typography=layout["type"], copy_key=copy_key(copy),
                base_hash=_hash(base), card_hash=_hash(out))


def _refresh(run_dir: Path, previous: dict, story: dict, copy: dict) -> int:
    """Только локальная правка текста. Не создаёт задач и не обращается к Vision."""
    base = run_dir / "design-base.jpg"
    if not base.is_file() or previous.get("base_hash") != _hash(base):
        print("DESIGN_FAILED missing or modified base")
        return 1
    board = previous["template"] == "infographic"
    template = previous["template"] if board else pick_template(story, copy)
    badge = previous["badge"] if board else badge_label(story, copy, template)
    title = (copy.get("title") or "").strip()
    # Сохраняем весь защищённый участок с героем, даже если новый заголовок длиннее.
    top = 0 if board else previous.get("safe_top", previous["slots"]["badge"][1])
    try:
        layout = plan_layout(template, badge, title, card_facts(story, copy), min_top=top)
        layout["reference_style"] = previous.get("reference_style", "stadium")
        if previous.get("grid"):
            layout["grid"] = previous["grid"]
        previous.update(template=template, badge=badge, headline=title)
        _overlay(run_dir, layout, copy, previous)
    except (ValueError, OSError, KeyError) as exc:
        print(f"DESIGN_FAILED {_error(exc)}")
        return 1
    write_json(run_dir / "design.json", previous)
    print("updated typography")
    return 0


def compose(run_dir: Path, *, refresh_only: bool = False) -> int:
    story = read_json(run_dir / "story.json")
    photo = read_json(run_dir / "photo.json")
    copy = read_json(run_dir / "copy.json")
    kind_path = run_dir / "photo-kind.json"
    kind = read_json(kind_path) if kind_path.exists() else {}
    src = run_dir / photo["file"]
    out = run_dir / "designed.jpg"
    design_path = run_dir / "design.json"
    source_hash = _hash(src)
    if design_path.exists():
        previous = read_json(design_path)
        same = previous.get("story_url") == story.get("url") and previous.get("source_hash", source_hash) == source_hash
        if not same:
            print("DESIGN_FAILED source changed, use a fresh run")
            return 1
        if previous.get("status") == "ok" and previous.get("layout_version"):
            if previous.get("copy_key") != copy_key(copy) or not out.is_file():
                return _refresh(run_dir, previous, story, copy)
            if previous.get("card_hash") != _hash(out):
                print("DESIGN_FAILED modified card")
                return 1
        if previous.get("status") == "ok" and out.is_file():
            print(f"reused {previous.get('engine')} template={previous.get('template')}")
            return 0
        if previous.get("status") == "fail":
            print(f"DESIGN_FAILED {previous.get('flux_error') or 'already failed'}")
            return 1

    if refresh_only:
        print("DESIGN_FAILED no existing cover")
        return 1
    with Image.open(src) as original:
        width, height = original.size
        source_size = ImageOps.exif_transpose(original).size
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
        "engine": spec["id"], "headline": headline, "prompt_profile": prompt_profile(spec),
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
        # Построчный OCR исходника отделён от общего analyze в inspect_photo.
        if not kind.get("board_from_source"):
            if not os.environ.get("KIE_API_KEY", "").strip():
                return original_photo("KIE_API_KEY is empty")
            try:
                kind.update(read_board(src, source=True))
            except Exception as exc:
                return fail(f"исходник не прочитан: {_error(exc)}")
            kind["board_from_source"] = True
            write_json(kind_path, kind)
        if not kind.get("data_complete") or not kind.get("facts"):
            if not os.environ.get("KIE_API_KEY", "").strip():
                return original_photo("KIE_API_KEY is empty")
            return fail("исходная таблица прочитана не полностью")
        meta["numbers_before"] = kind.get("numbers") or []
    preferred = reference_style(template, meta["badge"], kind, source_size, story.get("url") or source_hash)
    try:
        style, reference = resolve_reference(preferred)
        meta.update(reference_style=style, reference_file=reference.name, reference_hash=_hash(reference))
    except (OSError, ValueError, TypeError, KeyError):
        return original_photo("channel style reference is unavailable")
    if style != preferred:
        meta["unavailable_reference"] = preferred
    facts = card_facts(story, copy)
    try:
        layout = plan_layout(template, meta["badge"], headline, facts)
        layout["reference_style"] = style
        if board:
            if grid := plan_grid(kind, layout):
                meta["grid"] = layout["grid"] = grid
            prompt = infographic_prompt(kind, headline, model=spec, layout=layout)
        else:
            prompt = build_prompt(story, copy, template, facts, model=spec, layout=layout,
                                  kind=kind, source_size=source_size)
            meta["safe_top"] = layout["slots"]["hero"][1] + layout["slots"]["hero"][3] + 14
    except (ValueError, OSError) as exc:
        return fail(_error(exc))
    base = run_dir / "design-base.jpg"
    if len(prompt) > 20000:
        return fail("промпт не помещается целиком, обрезать данные нельзя")
    meta["input_hash"] = hashlib.sha256((source_hash + meta["reference_hash"] + spec["id"] + prompt).encode()).hexdigest()
    (run_dir / "design-prompt.txt").write_text(prompt, encoding="utf-8")
    try:
        if not reference.is_file():
            raise FluxUnavailable("channel style reference is missing")
        if board:
            flux = render_infographic(src, reference, prompt, base, side, model=spec)
        else:
            flux = render_card(src, reference, prompt, base, model=spec)
        if not base.is_file():
            return fail("генератор вернул результат без файла")
    except Exception as exc:
        if isinstance(exc, (FluxUnavailable, httpx.HTTPError)) or non_retryable_error(str(exc)):
            return original_photo(_error(exc))
        return fail(_error(exc))

    meta.update(engine=flux["model"], model_label=flux.get("model_label") or spec["label"],
                task_id=flux["task_id"], resolution=flux.get("resolution", "1K"))
    try:
        _overlay(run_dir, layout, copy, meta)
    except (OSError, ValueError, KeyError) as exc:
        return fail(f"не удалось собрать обложку: {_error(exc)}")
    if board:
        # Если Kie уже ответила, ошибка сверки никогда не разрешает исходник.
        try:
            after = read_board(out)
            error = board_error(kind, after)
            meta.update(numbers_after=after["numbers"], rows_ok=not error, rows=len(kind["facts"]))
        except Exception as exc:
            return fail(f"не удалось проверить данные: {_error(exc)}")
        if error:
            return fail(error)
        meta["numbers_ok"] = True
    write_json(design_path, {**meta, "status": "ok", "file": out.name})
    print(f"designed template={template} reference={style} {side}x{side}")
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--force", action="store_true", help="для совместимости, не разрешает повторную оплату")
    parser.add_argument("--refresh-text", action="store_true", help="только перевёрстка готовой основы, без запросов")
    args = parser.parse_args()
    run_dir = args.run_dir
    if not (run_dir / "copy.json").exists():
        print("ERROR copy.json is required before design")
        return 1
    with file_lock(run_dir / ".compose.lock"):
        return compose(run_dir, refresh_only=args.refresh_text)


if __name__ == "__main__":
    raise SystemExit(main())
