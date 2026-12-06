#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.feeds import dedupe_batch, parse_feed  # noqa: E402
from newsagent.lexicon import load_lexicon  # noqa: E402
from newsagent.runtime import load_dotenv, now_msk, repo_root, write_json  # noqa: E402
from newsagent.tg_sources import collect_channels  # noqa: E402

CACHE_TTL = 10 * 60


def fetch_payloads(sources: dict) -> tuple[dict[str, bytes], list[str]]:
    cache_dir = repo_root() / "memory" / "feed-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    payloads: dict[str, bytes] = {}
    errors: list[str] = []
    stale: list[dict] = []
    for source in sources["feeds"]:
        cache_path = cache_dir / f"{source['id']}.xml"
        if cache_path.exists() and time.time() - cache_path.stat().st_mtime < CACHE_TTL:
            payloads[source["id"]] = cache_path.read_bytes()
        else:
            stale.append(source)

    def fetch(source: dict) -> tuple[dict, bytes]:
        response = httpx.get(
            source["url"],
            headers={"User-Agent": "Mozilla/5.0"},
            follow_redirects=True,
            timeout=25,
        )
        response.raise_for_status()
        return source, response.content

    with ThreadPoolExecutor(max_workers=min(7, len(stale) or 1)) as pool:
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


def collect(sources: dict, payloads: dict[str, bytes], now, max_age: float) -> list[dict]:
    items: list[dict] = []
    lexicon = load_lexicon()
    for source in sources["feeds"]:
        payload = payloads.get(source["id"])
        if payload:
            items.extend(parse_feed(payload, source, now, max_age, lexicon=lexicon))
    return items


def merge_pool(primary: list[dict], extra: list[dict]) -> list[dict]:
    """Свежие остаются впереди. Новые адреса дописываются, уже виденные не затираются."""
    seen = {item["url"] for item in primary}
    merged = list(primary)
    for item in extra:
        if item["url"] in seen:
            continue
        merged.append(item)
        seen.add(item["url"])
    return merged


def widen_hours(sources: dict) -> float:
    day = float(sources.get("telegram_max_age_hours", 24))
    return max(day * 2, float(sources.get("expand_age_hours", day)))


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--widen", action="store_true")
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    if not run_dir.is_absolute():
        run_dir = repo_root() / run_dir
    sources = json.loads((repo_root() / "shared" / "sources.json").read_text(encoding="utf-8"))
    existing = {}
    if (run_dir / "candidates.json").exists():
        existing = json.loads((run_dir / "candidates.json").read_text(encoding="utf-8"))
    if not args.widen and existing.get("widened"):
        print(f"candidates={len(existing.get('items') or [])} widened=kept")
        return 0
    now = now_msk()
    channels = sources.get("telegram_channels") or []
    items: list[dict] = []
    errors: list[str] = []
    skipped: dict = {}
    day_hours = float(sources.get("telegram_max_age_hours", 24))
    hours = widen_hours(sources) if args.widen else day_hours
    if channels:
        items, errors, skipped = collect_channels(channels, now, hours)
    rss = args.widen or (not items and sources.get("rss_fallback", not channels))
    if rss:
        payloads, feed_errors = fetch_payloads(sources)
        errors += feed_errors
        rss_hours = widen_hours(sources) if args.widen else float(sources["max_age_hours"])
        extra = collect(sources, payloads, now, rss_hours)
        if not extra and not args.widen:
            extra = collect(sources, payloads, now, float(sources["expand_age_hours"]))
        items = merge_pool(items, extra)
    if not args.widen:
        items = dedupe_batch(items)
    else:
        items = merge_pool(existing.get("items") or [], items)
    payload = {"items": items, "errors": errors, "skipped": skipped, "widened": bool(args.widen or existing.get("widened"))}
    write_json(run_dir / "candidates.json", payload)
    print(f"candidates={len(items)} feed_errors={len(errors)} skipped={sum(skipped.values())} widened={str(payload['widened']).lower()}")
    total = len(channels) + (len(sources["feeds"]) if rss else 0)
    if not items and errors and len(errors) >= total:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
