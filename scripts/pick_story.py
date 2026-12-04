#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.editor import cached_ratings, final_score  # noqa: E402
from newsagent.memory import connect, is_duplicate, recent_titles  # noqa: E402
from newsagent.runtime import load_dotenv, read_json, repo_root, write_json  # noqa: E402


def shortlist_size() -> int:
    sources = json.loads((repo_root() / "shared" / "sources.json").read_text(encoding="utf-8"))
    return int(sources.get("editor_shortlist", 8))


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    if not run_dir.is_absolute():
        run_dir = repo_root() / run_dir
    payload = read_json(run_dir / "candidates.json")
    exclude = set()
    exclude_path = run_dir / "exclude.json"
    if exclude_path.exists():
        exclude = set(read_json(exclude_path).get("urls") or [])
    conn = connect(repo_root() / "memory" / "news.db")
    skipped = []
    shortlist: list[dict] = []
    limit = shortlist_size()
    for item in sorted(payload.get("items") or [], key=lambda row: row.get("score", 0), reverse=True):
        if item["url"] in exclude:
            skipped.append({"url": item["url"], "reason": "excluded"})
            continue
        duplicate, reason = is_duplicate(conn, item)
        if duplicate:
            skipped.append({"url": item["url"], "reason": reason})
            continue
        shortlist.append(item)
        if len(shortlist) >= limit:
            break
    if not shortlist:
        write_json(
            run_dir / "memory-decision.json",
            {"duplicate": False, "selected_url": None, "reason": "no_fresh_story", "skipped": skipped},
        )
        print("NO_NEWS")
        return 2
    ratings, engine = cached_ratings(shortlist, recent_titles(conn))
    ordered = sorted(shortlist, key=lambda item: final_score(item, ratings.get(item["url"])), reverse=True)
    selected = ordered[0]
    if final_score(selected, ratings.get(selected["url"])) <= -1000:
        write_json(
            run_dir / "memory-decision.json",
            {"duplicate": False, "selected_url": None, "reason": "editor_skipped_all", "skipped": skipped},
        )
        print("NO_NEWS editor skipped every candidate")
        return 2
    rating = ratings.get(selected["url"]) or {}
    selected = {**selected, "editor": {"engine": engine, **rating}}
    write_json(
        run_dir / "memory-decision.json",
        {
            "duplicate": False,
            "selected_url": selected["url"],
            "reason": "new",
            "editor": engine,
            "skipped": skipped,
        },
    )
    write_json(run_dir / "story.json", selected)
    print(f"selected={selected['url']} editor={engine} importance={rating.get('importance', '-')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
