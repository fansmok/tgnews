from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from newsagent import ads_watch, outbox
from newsagent.memory import connect, pending_slots, set_slot_status
from newsagent.replan import conflict, relocate, replan_pending
from newsagent.runtime import read_json, write_json

MSK = ZoneInfo("Europe/Moscow")
DAY = datetime(2026, 12, 5, tzinfo=MSK)
NOW = DAY.replace(hour=10)


def at(hour, minute=0):
    return DAY.replace(hour=hour, minute=minute)


ADS = [{"time": at(15).isoformat(), "kind": "regular"}]


def test_conflicts_blackout_before_ad_and_overwrite_exception():
    assert conflict(at(15, 20), ADS) == "blackout"
    assert conflict(at(14, 45), ADS) == "before_ad"
    assert conflict(at(16), ADS) == ""
    assert conflict(at(13), ADS) == ""
    broadcast = [{"time": at(15).isoformat(), "kind": "broadcast"}, {"time": at(15, 30).isoformat(), "kind": "regular"}]
    assert conflict(at(15, 15), broadcast) == ""


def test_relocate_picks_the_nearest_free_slot_after_the_ad():
    new, _reason = relocate(at(15, 20), ADS, set(), NOW)
    assert at(15, 20) <= new <= at(16)
    assert conflict(new, ADS) == ""
    second, _ = relocate(at(15, 20), ADS, {new}, NOW)
    assert second != new


def test_replan_moves_only_conflicting_posts():
    pending = [
        {"publish_at": at(13), "status": "queued", "run_id": "A"},
        {"publish_at": at(15, 20), "status": "queued", "run_id": "B"},
    ]
    calls = []
    actions = replan_pending(pending, ADS, {at(13), at(15, 20)}, NOW, lambda row, new: (calls.append((row["run_id"], new)) or True, ""))
    assert [action["run_id"] for action in actions] == ["B"]
    assert actions[0]["status"] == "moved"
    assert calls[0][1] >= at(15, 20)


def test_outbox_sends_on_time_skips_blackout_and_marks_late(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "path", lambda: tmp_path / "outbox.json")
    now = at(12)
    outbox.enqueue("memory/runs/A", now - timedelta(minutes=1), "regular", "https://a")
    outbox.enqueue("memory/runs/B", now - timedelta(minutes=40), "regular", "https://b")
    outbox.enqueue("memory/runs/C", now + timedelta(hours=2), "regular", "https://c")
    sent = []
    results = outbox.dispatch(lambda: now, lambda entry: (sent.append(entry["run_dir"]) or "sent", "1"))
    assert sent == ["memory/runs/A"]
    assert {row["run_dir"]: row["status"] for row in results} == {"memory/runs/A": "sent", "memory/runs/B": "missed"}
    assert outbox.queued_runs() == {"C"}

    outbox.enqueue("memory/runs/D", now - timedelta(minutes=1), "regular", "https://d")
    assert outbox.dispatch(lambda: now, lambda entry: ("sent", ""), blocked=lambda _now: True) == []
    assert "D" in outbox.queued_runs()
    assert outbox.reschedule(now - timedelta(minutes=1), now + timedelta(hours=1))
    assert outbox.dispatch(lambda: now, lambda entry: ("sent", "")) == []


def test_new_ad_schedule_moves_a_queued_post(tmp_path, monkeypatch):
    monkeypatch.setattr(ads_watch, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(outbox, "path", lambda: tmp_path / "memory" / "outbox.json")
    conn = connect(tmp_path / "memory" / "news.db")
    set_slot_status(conn, at(15, 20), "queued", "R1")
    outbox.enqueue("memory/runs/R1", at(15, 20), "regular", "https://r1")
    write_json(tmp_path / "memory" / "runs" / "R1" / "publish-result.json", {"status": "queued", "publish_at": at(15, 20).isoformat()})

    assert ads_watch.sync([], now=NOW)["moves"] == []
    result = ads_watch.sync(ADS, now=NOW)
    assert result["changed"] is True
    [move] = result["moves"]
    assert move["status"] == "moved"
    [row] = pending_slots(conn, NOW)
    assert row["publish_at"].isoformat() == move["to"]
    assert outbox.load()[0]["publish_at"] == move["to"]
    stored = read_json(tmp_path / "memory" / "runs" / "R1" / "publish-result.json")
    assert stored["publish_at"] == move["to"]
    assert stored["replanned_from"] == at(15, 20).isoformat()
    assert ads_watch.sync(ADS, now=NOW)["changed"] is False
