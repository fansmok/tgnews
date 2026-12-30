#!/usr/bin/env python3
"""Решает, обычное это фото или новость-картинка (таблица, статистика, претенденты)."""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.editing import caption_board  # noqa: E402
from newsagent.gemini import GeminiUnavailable  # noqa: E402
from newsagent.runtime import load_dotenv, read_json, repo_root, write_json  # noqa: E402
from newsagent.vision import STORY_TYPES, complete_captions, analyze, classify_source_board, is_infographic, label_for, needs_translation, read_board  # noqa: E402


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    if not run_dir.is_absolute():
        run_dir = repo_root() / run_dir
    photo = read_json(run_dir / "photo.json")
    if photo.get("status") != "ok":
        print("skip no photo")
        return 0
    story = read_json(run_dir / "story.json")
    image = run_dir / photo["file"]
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    if photo.get("story_url", story.get("url")) != story.get("url") or photo.get("sha256", digest) != digest:
        print("PHOTO_FAILED файл не соответствует выбранной новости")
        return 1
    cache = run_dir / "photo-kind.json"
    analysis = read_json(cache) if cache.exists() else {}
    context = "\n".join(str(story.get(key) or "") for key in ("title", "summary", "action", "post_text"))
    context_hash = hashlib.sha256(context.encode()).hexdigest()
    reused = (analysis.get("source_hash") == digest and analysis.get("story_url") == story.get("url")
              and analysis.get("context_hash") == context_hash)
    if not reused:
        analysis = analyze(story, image)
    visual = "infographic" if analysis.get("board_from_source") or is_infographic(analysis) else "photo"
    if (visual == "photo" and analysis.get("kind") == "photo" and analysis.get("news_in_image") is False
            and analysis.get("subtype") != "quote" and (board := caption_board(story))):
        analysis.update(board)
        visual = "infographic"
    if not analysis.get("board_from_source") and not (run_dir / "design.json").exists():
        # У сюжетной карточки нет второй таблицы. Берём все подписи из первого чтения.
        if analysis.get("subtype") in STORY_TYPES:
            if complete_captions(analysis):
                analysis.update(board_from_source=True, board_origin="vision")
            else:
                analysis.update(needs_source_board=True, data_complete=False, facts=[], numbers=[])
        elif visual == "photo" and analysis.get("engine") == "heuristic" and analysis.get("check_context"):
            analysis.update(needs_source_board=True, context_unverified=True)
        if analysis.get("needs_source_board") and not reused:
            (run_dir / "source-board.json").unlink(missing_ok=True)
    if (visual == "infographic" and not analysis.get("needs_source_board") and os.environ.get("KIE_API_KEY", "").strip()
            and not analysis.get("board_from_source") and not (run_dir / "design.json").exists()):
        # Построчное чтение нужно до написания текста. Эти же строки пойдут
        # в запрос Kie и независимую сверку готовой карточки.
        rows = None
        try:
            rows = read_board(image, source=True)
        except GeminiUnavailable:
            rows = classify_source_board(analysis)
            if rows is None:
                # Ту же картинку сможет прочитать резервный редактор с текстом за один проход.
                analysis.update(needs_source_board=True, data_complete=False, facts=[], numbers=[])
                if not reused:
                    (run_dir / "source-board.json").unlink(missing_ok=True)
        except Exception as exc:
            print(f"PHOTO_FAILED не удалось прочитать инфографику ({type(exc).__name__})")
            return 1
        if rows is not None:
            if not rows.get("data_complete") or not rows.get("facts"):
                print("PHOTO_FAILED исходная таблица прочитана не полностью")
                return 1
            analysis.update(rows, board_from_source=True)
            analysis.pop("needs_source_board", None)
    payload = {
        **analysis,
        "source_hash": digest,
        "context_hash": context_hash,
        "story_url": story.get("url"),
        "visual": visual,
        "label": label_for(analysis) if visual == "infographic" else "",
        "translate": visual == "infographic" and needs_translation(analysis),
    }
    write_json(cache, payload)
    story["visual"] = visual
    story.pop("image_facts", None)
    if visual == "infographic":
        story["image_facts"] = {
            "subtype": analysis.get("subtype") or "",
            "language": analysis.get("language") or "",
            "summary_ru": analysis.get("summary_ru") or "",
            "facts": list(analysis.get("facts") or []),
        }
    write_json(run_dir / "story.json", story)
    print(f"visual={visual} engine={'reused' if reused else analysis.get('engine')} translate={payload['translate']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
