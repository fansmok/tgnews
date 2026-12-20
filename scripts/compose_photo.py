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

from newsagent.branding import brand_spec, infographic_side, pick_template, pillow_footer  # noqa: E402
from newsagent.channel import reference_image  # noqa: E402
from newsagent.flux import FluxUnavailable, build_prompt, infographic_prompt, load_model, non_retryable_error, render_card, render_infographic  # noqa: E402
from newsagent.runtime import load_dotenv, parse_iso, read_json, write_json  # noqa: E402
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


def _kie_down(error: BaseException | str) -> bool:
    return isinstance(error, FluxUnavailable) or non_retryable_error(str(error))


def _keep_source_photo(run_dir: Path, photo: dict, story: dict, template: str, error: BaseException | str, input_hash: str) -> int:
    """Kie не ответила: в пост уходит файл источника байт в байт, без кадра и без рамки."""
    src = run_dir / photo["file"]
    out = run_dir / "designed.jpg"
    out.write_bytes(src.read_bytes())
    with Image.open(out) as image:
        width, height = image.size
    write_json(
        run_dir / "design.json",
        {
            "status": "ok",
            "engine": "photo",
            "fallback": "source",
            "template": template,
            "file": "designed.jpg",
            "width": width,
            "height": height,
            "source_file": photo["file"],
            "source_width": width,
            "source_height": height,
            "input_hash": input_hash,
            "flux_error": str(error)[:300],
            "story_url": story.get("url"),
        },
    )
    print(f"SOURCE_PHOTO {width}x{height}")
    return 0


def _source_numbers(run_dir: Path, photo_file: str, kind: dict) -> list[str]:
    listed = [str(item) for item in (kind.get("numbers") or []) if str(item).strip()]
    if listed:
        return listed
    return numbers_of(run_dir / photo_file)


def compose_infographic_card(run_dir: Path, story: dict, photo: dict, force: bool) -> int:
    """Чужая таблица или рейтинг перерисовываются Kie. Цифры сверяются, исходник в рамке не публикуется."""
    kind = read_json(run_dir / "photo-kind.json") if (run_dir / "photo-kind.json").exists() else {}
    out = run_dir / "designed.jpg"
    design_path = run_dir / "design.json"
    spec = load_model(run_dir, str(story.get("url") or run_dir.name))
    fingerprint = hashlib.sha256((run_dir / photo["file"]).read_bytes())
    fingerprint.update(spec["id"].encode())
    fingerprint.update(json.dumps(kind, sort_keys=True, ensure_ascii=False).encode())
    input_hash = fingerprint.hexdigest()
    if design_path.exists():
        previous = read_json(design_path)
        same_story = previous.get("story_url") == story.get("url")
        if out.exists() and previous.get("status") == "ok" and same_story and previous.get("numbers_ok"):
            print(f"reused infographic {previous.get('width')}x{previous.get('height')}")
            return 0
        if previous.get("status") == "fail" and same_story:
            print(f"DESIGN_FAILED {previous.get('flux_error') or 'already failed'}")
            return 1
    side = infographic_side()
    headline = (read_json(run_dir / "copy.json").get("title") or story.get("title") or "").strip()
    reference = reference_image()
    prompt = infographic_prompt(kind, headline)
    listed = [str(item) for item in (kind.get("numbers") or []) if str(item).strip()]
    try:
        before = listed or _source_numbers(run_dir, photo["file"], kind)
    except Exception as exc:  # noqa: BLE001
        out.unlink(missing_ok=True)
        write_json(
            design_path,
            {
                "status": "fail",
                "engine": "infographic",
                "template": "infographic",
                "file": "",
                "flux_error": f"цифры исходника не прочитаны: {exc}"[:300],
                "input_hash": input_hash,
                "story_url": story.get("url"),
            },
        )
        print("DESIGN_FAILED numbers")
        return 1
    last_error = "инфографика не перерисована"
    last_exc: BaseException | None = None
    flux: dict = {}
    after: list[str] = []
    try:
        if not reference.exists():
            raise FluxUnavailable("channel style reference is missing")
        flux = render_infographic(run_dir / photo["file"], reference, prompt, out, side, model=spec)
        if not out.exists():
            raise FluxUnavailable("redraw file was not saved")
        after = numbers_of(out)
    except Exception as exc:  # noqa: BLE001
        last_exc = exc
        last_error = str(exc)[:300]
        out.unlink(missing_ok=True)
    else:
        if (not before and not after) or same_numbers(before, after):
            with Image.open(run_dir / photo["file"]) as original:
                source_width, source_height = original.size
            write_json(
                design_path,
                {
                    "status": "ok",
                    "engine": flux.get("model") or "infographic",
                    "model_label": flux.get("model_label") or spec["label"],
                    "template": "infographic",
                    "file": "designed.jpg",
                    "width": side,
                    "height": side,
                    "task_id": flux.get("task_id"),
                    "source_file": photo["file"],
                    "source_width": source_width,
                    "source_height": source_height,
                    "input_hash": input_hash,
                    "numbers_ok": True,
                    "numbers_before": before[:40],
                    "numbers_after": after[:40],
                    "story_url": story.get("url"),
                },
            )
            print(f"redrawn infographic {side}x{side}")
            return 0
        last_error = "цифры на перерисовке не совпали с исходником"
        last_exc = None
        out.unlink(missing_ok=True)
    if last_exc is not None and _kie_down(last_exc):
        return _keep_source_photo(run_dir, photo, story, "infographic", last_exc, input_hash)
    write_json(
        design_path,
        {
            "status": "fail",
            "engine": "infographic",
            "template": "infographic",
            "file": "",
            "flux_error": last_error,
            "input_hash": input_hash,
            "story_url": story.get("url"),
            "numbers_ok": False,
            "numbers_before": before[:40],
            "numbers_after": after[:40],
        },
    )
    print(f"DESIGN_FAILED {last_error}")
    return 1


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
    # Таблица и рейтинг тоже уходят в Kie: факты те же, рисунок уже канала. Портрет — обычная карточка.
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
    reference = reference_image()
    fingerprint = hashlib.sha256()
    fingerprint.update(json.dumps(story, sort_keys=True, ensure_ascii=False).encode())
    fingerprint.update(json.dumps(copy, sort_keys=True, ensure_ascii=False).encode())
    fingerprint.update(template.encode())
    fingerprint.update((run_dir / photo["file"]).read_bytes())
    if reference.exists():
        fingerprint.update(reference.read_bytes())
    spec = load_model(run_dir, str(story.get("url") or run_dir.name))
    fingerprint.update(spec["id"].encode())
    input_hash = fingerprint.hexdigest()
    if design_path.exists() and out.exists():
        previous = read_json(design_path)
        same_story = previous.get("story_url") == story.get("url")
        if previous.get("status") == "ok" and same_story:
            print(f"reused {previous.get('engine', 'design')} template={template} 600x600")
            return 0
    if design_path.exists():
        previous = read_json(design_path)
        if previous.get("status") == "fail" and previous.get("story_url") == story.get("url"):
            print(f"DESIGN_FAILED {previous.get('flux_error') or 'already failed'}")
            return 1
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
            model=spec,
        )
        meta["engine"] = flux["model"]
        meta["model_label"] = flux.get("model_label") or spec["label"]
        meta["task_id"] = flux["task_id"]
        meta["resolution"] = flux["resolution"]
    except Exception as exc:  # noqa: BLE001
        if _kie_down(exc):
            return _keep_source_photo(run_dir, photo, story, template, exc, input_hash)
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
        err_text = (str(exc).strip() or exc.__class__.__name__)[:200]
        print(f"DESIGN_FAILED {err_text}")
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
