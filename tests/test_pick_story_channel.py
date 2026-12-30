import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from newsagent.memory import MSK, connect
from newsagent.runtime import write_json


def _pick_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "pick_story.py"
    spec = importlib.util.spec_from_file_location("pick_story", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pick_story_skips_stories_already_in_the_channel(tmp_path, monkeypatch):
    pick = _pick_module()
    root = tmp_path / "repo"
    memory = root / "memory"
    memory.mkdir(parents=True)
    (memory / "runs" / "R-test").mkdir(parents=True)
    run_dir = memory / "runs" / "R-test"
    publish_at = datetime(2026, 12, 30, 21, 0, tzinfo=MSK)
    write_json(
        run_dir / "slot-plan.json",
        {"publish_at": publish_at.isoformat(timespec="seconds")},
    )
    dup = {
        "url": "https://t.me/x/1",
        "title": "Гарри Кейн сообщил, что новый контракт с «Баварией» чрезвычайно близок",
        "summary": "",
        "score": 50,
    }
    fresh = {
        "url": "https://t.me/x/2",
        "title": "«Милан» сменил тренера",
        "summary": "Клуб официально объявил об уходе",
        "score": 40,
    }
    write_json(run_dir / "candidates.json", {"items": [dup, fresh]})
    monkeypatch.setattr(pick, "repo_root", lambda: root)
    monkeypatch.setattr(pick, "memory_dir", lambda _root: memory)
    monkeypatch.setattr(pick, "load_dotenv", lambda: None)
    monkeypatch.setattr(pick, "batch_urls", lambda: set())
    monkeypatch.setattr(pick, "shortlist_size", lambda: 8)
    monkeypatch.setattr(
        pick,
        "cached_ratings",
        lambda shortlist, _titles: ({item["url"]: {"importance": 5} for item in shortlist}, "test"),
    )
    import newsagent.ads_watch as ads_watch

    monkeypatch.setattr(
        ads_watch,
        "adopt_channel",
        lambda **kwargs: {
            "status": "ok",
            "posts": [
                {
                    "text": "Новый контракт Кейна с «Баварией» крайне близок",
                    "date": publish_at.astimezone(timezone.utc),
                }
            ],
        },
    )
    db_path = memory / "news.db"
    monkeypatch.setattr(sys, "argv", ["pick_story.py", "--run-dir", str(run_dir)])

    assert pick.main() == 0
    story = json.loads((run_dir / "story.json").read_text(encoding="utf-8"))
    assert story["url"] == fresh["url"]
    decision = json.loads((run_dir / "memory-decision.json").read_text(encoding="utf-8"))
    reasons = {row["url"]: row["reason"] for row in decision["skipped"]}
    assert reasons[dup["url"]].startswith("channel:")