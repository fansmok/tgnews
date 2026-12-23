#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.channel import sources as channel_sources  # noqa: E402
from newsagent.editor import cached_ratings, final_score  # noqa: E402
from newsagent.memory import connect, is_duplicate, pick_story_record, recent_titles  # noqa: E402
from newsagent.runtime import memory_dir, file_lock, iso, load_dotenv, now_msk, read_json, repo_root, write_json  # noqa: E402

BATCH_URLS = "batch-urls.json"


def shortlist_size() -> int:
    sources = channel_sources()
    return int(sources.get("editor_shortlist", 8))


def batch_urls() -> set[str]:
    path = memory_dir(repo_root()) / BATCH_URLS
    if not path.exists():
        return set()
    payload = read_json(path)
    if payload.get("date") != now_msk().date().isoformat():
        return set()
    return set(payload.get("urls") or [])


def select_unskipped(pool: list[dict], limit: int, rate, claim) -> tuple[dict | None, dict, str]:
    """Идёт по шорт-листам дальше, если редактор забраковал свежие: следующий список чуть старше."""
    engine = "none"
    limit = max(1, limit)
    offset = 0
    while offset < len(pool):
        shortlist = pool[offset : offset + limit]
        ratings, engine = rate(shortlist)
        ordered = sorted(shortlist, key=lambda item: final_score(item, ratings.get(item["url"])), reverse=True)
        for item in ordered:
            if final_score(item, ratings.get(item["url"])) <= -1000:
                continue
            if claim(item):
                return item, ratings.get(item["url"]) or {}, engine
        offset += limit
    return None, {}, engine


def remember_batch_url(url: str) -> None:
    path = memory_dir(repo_root()) / BATCH_URLS
    with file_lock(path.with_suffix(".lock")):
        urls = batch_urls()
        urls.add(url)
        write_json(path, {"date": now_msk().date().isoformat(), "urls": sorted(urls), "updated_at": iso(now_msk())})


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    if not run_dir.is_absolute():
        run_dir = repo_root() / run_dir
    if (run_dir / "story.json").exists():
        story = read_json(run_dir / "story.json")
        print(f"story reused {story.get('url') or ''}".strip())
        return 0
    payload = read_json(run_dir / "candidates.json")
    exclude = set()
    exclude_path = run_dir / "exclude.json"
    if exclude_path.exists():
        exclude = set(read_json(exclude_path).get("urls") or [])
    exclude |= batch_urls()
    conn = connect(memory_dir(repo_root()) / "news.db")
    skipped = []
    pool: list[dict] = []
    limit = shortlist_size()
    for item in sorted(payload.get("items") or [], key=lambda row: row.get("score", 0), reverse=True):
        if item["url"] in exclude:
            skipped.append({"url": item["url"], "reason": "excluded"})
            continue
        duplicate, reason = is_duplicate(conn, item)
        if duplicate:
            skipped.append({"url": item["url"], "reason": reason})
            continue
        pool.append(item)
    if not pool:
        write_json(
            run_dir / "memory-decision.json",
            {"duplicate": False, "selected_url": None, "reason": "no_fresh_story", "skipped": skipped},
        )
        print("NO_NEWS")
        return 2
    titles = recent_titles(conn)

    def claim(item: dict) -> bool:
        if pick_story_record(conn, item):
            return True
        skipped.append({"url": item["url"], "reason": "picked_by_other_run"})
        return False

    selected, rating, engine = select_unskipped(
        pool,
        limit,
        lambda shortlist: cached_ratings(shortlist, titles),
        claim,
    )
    if not selected:
        write_json(
            run_dir / "memory-decision.json",
            {
                "duplicate": False,
                "selected_url": None,
                "reason": "editor_skipped_all" if pool else "no_fresh_story",
                "skipped": skipped,
            },
        )
        print("NO_NEWS")
        return 2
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
    remember_batch_url(selected["url"])
    print(f"selected={selected['url']} editor={engine} importance={rating.get('importance', '-')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())