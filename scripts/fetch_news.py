#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.channel import sources as channel_sources  # noqa: E402
from newsagent.channels import fetch_public_posts  # noqa: E402
from newsagent.feeds import apply_views, dedupe_batch, parse_feed  # noqa: E402
from newsagent.lexicon import load_lexicon  # noqa: E402
from newsagent.runtime import memory_dir, load_dotenv, now_msk, parse_iso, read_json, repo_root, write_json  # noqa: E402
from newsagent.telegram_ids import is_private  # noqa: E402
from newsagent.telegram_news import channel_items  # noqa: E402

CACHE_TTL = 10 * 60
TG_CACHE_TTL = 5 * 60


def enabled(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row.get("enabled", True)]


def active_feeds(sources: dict) -> list[dict]:
    """RSS выключен флагом rss_enabled: новости берутся только из Telegram."""
    if sources.get("rss_enabled") is False:
        return []
    return enabled(sources.get("feeds") or [])


def _cache_dir() -> Path:
    path = memory_dir(repo_root()) / "feed-cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def fetch_payloads(sources: dict) -> tuple[dict[str, bytes], list[str]]:
    cache_dir = _cache_dir()
    payloads: dict[str, bytes] = {}
    errors: list[str] = []
    stale: list[dict] = []
    for source in active_feeds(sources):
        cache_path = cache_dir / f"{source['id']}.xml"
        if cache_path.exists() and time.time() - cache_path.stat().st_mtime < CACHE_TTL:
            payloads[source["id"]] = cache_path.read_bytes()
        else:
            stale.append(source)

    def fetch(source: dict) -> tuple[dict, bytes]:
        response = httpx.get(
            source["url"],
            headers={"accept": "*/*"},
            follow_redirects=True,
            timeout=25,
        )
        response.raise_for_status()
        return source, response.content

    with ThreadPoolExecutor(max_workers=min(8, len(stale) or 1)) as pool:
        futures = {pool.submit(fetch, source): source for source in stale}
        for future in as_completed(futures):
            source = futures[future]
            try:
                _source, payload = future.result()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{source['id']}: {exc.__class__.__name__}")
                continue
            payloads[source["id"]] = payload
            (cache_dir / f"{source['id']}.xml").write_bytes(payload)
    return payloads, errors


def _encode_posts(posts: list[dict]) -> list[dict]:
    return [{**post, "message_at": post["message_at"].isoformat()} for post in posts]


def _decode_posts(rows: list[dict]) -> list[dict]:
    return [{**row, "message_at": datetime.fromisoformat(row["message_at"])} for row in rows]


def stack_candidates(fresh: list[dict], wider: list[dict], *, fresh_limit: int, older_limit: int) -> list[dict]:
    """Сначала свежие. Следом — чуть более старые с тех же каналов, если свежие уже разобраны."""
    lead = list(fresh[:fresh_limit])
    seen = {item["url"] for item in lead}
    older = [item for item in wider if item["url"] not in seen]
    older.sort(key=lambda row: (row.get("age_hours") is None, row.get("age_hours") or 0))
    return lead + older[:older_limit]


def fetch_channels(sources: dict) -> tuple[dict[str, list[dict]], list[str]]:
    cache_dir = _cache_dir()
    posts: dict[str, list[dict]] = {}
    errors: list[str] = []
    stale: list[dict] = []
    pages = max(1, int(sources.get("preview_pages", 1)))
    private = []
    for channel in enabled(sources.get("telegram_channels") or []):
        if is_private(channel["handle"]):
            private.append(channel)
            continue
        cache_path = cache_dir / f"{channel['id']}-p{pages}.json"
        if cache_path.exists() and time.time() - cache_path.stat().st_mtime < TG_CACHE_TTL:
            try:
                posts[channel["id"]] = _decode_posts(json.loads(cache_path.read_text(encoding="utf-8")))
                continue
            except (ValueError, KeyError, TypeError, OSError):
                pass
        stale.append(channel)
    with ThreadPoolExecutor(max_workers=min(8, len(stale) or 1)) as pool:
        futures = {
            pool.submit(fetch_public_posts, channel["handle"], 20, pages): channel for channel in stale
        }
        if private:
            from newsagent.private_news import read_sources
            extra, failures = read_sources(private, pages * 20)
            posts.update(extra)
            errors.extend(failures)
        for future in as_completed(futures):
            channel = futures[future]
            try:
                rows = future.result()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{channel['id']}: {exc.__class__.__name__}")
                continue
            posts[channel["id"]] = rows
            if rows:
                write_json(cache_dir / f"{channel['id']}-p{pages}.json", _encode_posts(rows))
    return posts, errors


def collect(
    sources: dict,
    payloads: dict[str, bytes],
    posts: dict[str, list[dict]],
    now,
    max_age: float,
    stale_at: datetime | None = None,
) -> list[dict]:
    items: list[dict] = []
    lexicon = load_lexicon()
    for source in active_feeds(sources):
        payload = payloads.get(source["id"])
        if payload:
            items.extend(parse_feed(payload, {**source, "kind": "rss"}, now, max_age, lexicon=lexicon, stale_at=stale_at))
    for channel in enabled(sources.get("telegram_channels") or []):
        rows = posts.get(channel["id"])
        if rows:
            source = {**channel, "kind": "telegram", "lang": "ru"}
            items.extend(channel_items(rows, source, now, max_age, lexicon, stale_at=stale_at))
    return apply_views(items)


def main() -> int:
    load_dotenv()
    if len(sys.argv) != 3 or sys.argv[1] != "--run-dir":
        print("usage: fetch_news.py --run-dir <dir>")
        return 1
    run_dir = Path(sys.argv[2])
    if not run_dir.is_absolute():
        run_dir = repo_root() / run_dir
    sources = channel_sources()
    now = now_msk()
    stale_at = now
    plan_path = run_dir / "slot-plan.json"
    if plan_path.exists():
        raw = read_json(plan_path).get("publish_at")
        if raw:
            stale_at = parse_iso(raw)
    if active_feeds(sources):
        with ThreadPoolExecutor(max_workers=2) as pool:
            rss_future = pool.submit(fetch_payloads, sources)
            tg_future = pool.submit(fetch_channels, sources)
            payloads, rss_errors = rss_future.result()
            posts, tg_errors = tg_future.result()
    else:
        payloads, rss_errors = {}, []
        posts, tg_errors = fetch_channels(sources)
    errors = rss_errors + tg_errors
    fresh_window = float(sources["max_age_hours"])
    fresh = dedupe_batch(collect(sources, payloads, posts, now, fresh_window, stale_at))
    if len(fresh) < int(sources.get("min_candidates", 1)):
        fresh_window = float(sources["expand_age_hours"])
        fresh = dedupe_batch(collect(sources, payloads, posts, now, fresh_window, stale_at))
    deeper_window = max(fresh_window, float(sources.get("deeper_age_hours") or sources["expand_age_hours"]))
    wider = dedupe_batch(collect(sources, payloads, posts, now, deeper_window, stale_at))
    items = stack_candidates(
        fresh,
        wider,
        fresh_limit=int(sources.get("max_candidates", 30)),
        older_limit=int(sources.get("older_candidates", 30)),
    )
    window = deeper_window
    total = len(active_feeds(sources)) + len(enabled(sources.get("telegram_channels") or []))
    write_json(run_dir / "candidates.json", {"items": items, "errors": errors, "window_hours": window})
    telegram = sum(1 for item in items if item.get("source_kind") == "telegram")
    print(f"candidates={len(items)} telegram={telegram} window={window:g}h feed_errors={len(errors)}")
    if not items and errors and len(errors) >= total:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())