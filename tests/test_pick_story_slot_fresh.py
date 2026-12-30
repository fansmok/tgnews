"""pick_story не берёт для слота сюжеты, которые produce отклонит по свежести."""
from __future__ import annotations

import importlib.util
import sys
from datetime import timedelta
from pathlib import Path

from newsagent.runtime import MSK, iso, write_json

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("pick_story", ROOT / "scripts" / "pick_story.py")
pick_story = importlib.util.module_from_spec(spec)
sys.modules["pick_story"] = pick_story
spec.loader.exec_module(pick_story)

SLOT = "2026-12-30T21:00:00+03:00"
STALE_ITEM = {
    "url": "https://t.me/sportsrufootball/48443",
    "title": "«Спартак» обыграл «Зенит» со счётом 2:1",
    "summary": "Текст",
    "published_at": "2026-12-30T10:00:05+03:00",
    "age_hours": 11,
    "score": 50,
    "action": "result",
    "post_text": "«Спартак» обыграл «Зенит» со счётом 2:1",
}
FRESH_ITEM = {
    **STALE_ITEM,
    "url": "https://t.me/sportsrufootball/99999",
    "title": "«Краснодар» подписал полузащитника",
    "post_text": "«Краснодар» подписал полузащитника",
    "action": "transfer",
    "published_at": iso((__import__("datetime").datetime.now(MSK) - timedelta(hours=2)).replace(microsecond=0)),
    "age_hours": 2,
    "score": 40,
}


def _run(tmp_path, monkeypatch, items):
    memory = tmp_path / "memory"
    memory.mkdir()
    runs = memory / "runs"
    run = runs / "slot"
    run.mkdir(parents=True)
    write_json(run / "slot-plan.json", {"publish_at": SLOT})
    write_json(run / "candidates.json", {"items": items})
    db = memory / "news.db"
    monkeypatch.setattr(pick_story, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(pick_story, "memory_dir", lambda root: root / "memory")
    monkeypatch.setattr(pick_story, "batch_urls", lambda: set())
    monkeypatch.setattr(pick_story, "shortlist_size", lambda: 8)
    monkeypatch.setattr(
        pick_story,
        "cached_ratings",
        lambda shortlist, titles: ({u["url"]: {"importance": 5} for u in shortlist}, "score"),
    )
    from newsagent.memory import connect as db_connect

    monkeypatch.setattr(pick_story, "connect", db_connect)
    db_connect(db)
    monkeypatch.setattr(pick_story, "recent_titles", lambda conn: [])
    monkeypatch.setattr(pick_story, "pick_story_record", lambda conn, item: True)
    monkeypatch.setattr(pick_story, "remember_batch_url", lambda url: None)
    monkeypatch.setattr(sys, "argv", ["pick_story.py", "--run-dir", str(run)])
    return pick_story.main(), run


def test_stale_candidate_skipped_when_fresh_exists(tmp_path, monkeypatch):
    code, run = _run(tmp_path, monkeypatch, [STALE_ITEM, FRESH_ITEM])
    assert code == 0
    assert read_json(run / "story.json")["url"] == FRESH_ITEM["url"]
    skipped = {row["url"]: row["reason"] for row in read_json(run / "memory-decision.json")["skipped"]}
    assert skipped[STALE_ITEM["url"]].startswith("stale:")


def test_only_stale_candidates_yield_no_news(tmp_path, monkeypatch):
    code, run = _run(tmp_path, monkeypatch, [STALE_ITEM])
    assert code == 2
    decision = read_json(run / "memory-decision.json")
    assert decision["reason"] == "no_fresh_story"
    assert any(row["reason"].startswith("stale:") for row in decision["skipped"])


def test_prefers_max_age_window_when_young_and_old(tmp_path, monkeypatch):
    old_transfer = {**FRESH_ITEM, "url": "https://t.me/x/1", "age_hours": 20, "score": 99}
    code, run = _run(tmp_path, monkeypatch, [old_transfer, FRESH_ITEM])
    assert code == 0
    assert read_json(run / "story.json")["url"] == FRESH_ITEM["url"]


def read_json(path):
    from newsagent.runtime import read_json as _read

    return _read(path)