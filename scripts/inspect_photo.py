#!/usr/bin/env python3
"""Решает, обычное это фото или новость-картинка (таблица, статистика, претенденты)."""
from __future__ import annotations

import argparse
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
    if (run_dir / "photo-kind.json").exists() and (run_dir / "story.json").exists():
        kind = read_json(run_dir / "photo-kind.json")
        print(f"visual={kind.get('visual') or 'photo'} engine=reused translate={kind.get('translate')}")
        return 0
    story = read_json(run_dir / "story.json")
    analysis = analyze(story, run_dir / photo["file"])
    visual = "infographic" if is_infographic(analysis) else "photo"
    payload = {
        **analysis,
        "visual": visual,
        "label": label_for(analysis) if visual == "infographic" else "",
        "translate": visual == "infographic" and needs_translation(analysis),
    }
    write_json(run_dir / "photo-kind.json", payload)
    story["visual"] = visual
    if visual == "infographic":
        story["image_facts"] = {
            "subtype": analysis.get("subtype") or "",
            "language": analysis.get("language") or "",
            "summary_ru": analysis.get("summary_ru") or "",
            "facts": list(analysis.get("facts") or [])[:8],
        }
    write_json(run_dir / "story.json", story)
    print(f"visual={visual} engine={analysis.get('engine')} translate={payload['translate']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
