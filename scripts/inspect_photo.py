#!/usr/bin/env python3
"""Решает, обычное это фото или новость-картинка (таблица, статистика, претенденты)."""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.runtime import load_dotenv, read_json, repo_root, write_json  # noqa: E402
from newsagent.vision import analyze, is_infographic, label_for, needs_translation  # noqa: E402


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
    cache = run_dir / "photo-kind.json"
    analysis = read_json(cache) if cache.exists() else {}
    context = "\n".join(str(story.get(key) or "") for key in ("title", "summary", "action"))
    context_hash = hashlib.sha256(context.encode()).hexdigest()
    reused = (analysis.get("source_hash") == digest and analysis.get("story_url") == story.get("url")
              and analysis.get("context_hash") == context_hash)
    if not reused:
        analysis = analyze(story, image)
    visual = "infographic" if is_infographic(analysis) else "photo"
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
