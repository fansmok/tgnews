import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_news  # noqa: E402


def test_pool_keeps_every_story_and_appends_new_sources():
    primary = [{"url": f"https://t.me/a/{index}", "score": 100 - index} for index in range(40)]
    extra = [{"url": "https://t.me/a/1", "score": 1}, {"url": "https://example.com/late", "score": 50}]
    merged = fetch_news.merge_pool(primary, extra)
    assert len(merged) == 41
    assert merged[0]["url"] == "https://t.me/a/0"
    assert merged[-1]["url"] == "https://example.com/late"


def test_widen_hours_reaches_past_one_day():
    assert fetch_news.widen_hours({"telegram_max_age_hours": 24, "expand_age_hours": 36}) == 48


def test_day_fetch_does_not_shrink_a_widened_pool(tmp_path: Path, monkeypatch):
    run = tmp_path / "day"
    run.mkdir()
    payload = {"items": [{"url": f"https://t.me/a/{index}"} for index in range(40)], "widened": True}
    (run / "candidates.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["fetch_news.py", "--run-dir", str(run)])
    assert fetch_news.main() == 0
    kept = json.loads((run / "candidates.json").read_text(encoding="utf-8"))
    assert len(kept["items"]) == 40
    assert kept["widened"] is True
