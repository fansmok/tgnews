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
    new, reason = relocate(at(15, 20), ADS, set(), NOW)
    assert reason == "regular"
    assert new >= at(16)
    assert new not in {at(16), at(16, 30)}
    assert conflict(new, ADS) == ""
    second, _ = relocate(at(15, 20), ADS, {new}, NOW)
    assert second != new
    assert second not in {at(16), at(16, 30)}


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


def test_post_next_to_a_free_overwrite_steps_aside():
    pending = [{"publish_at": at(16, 10), "status": "scheduled", "run_id": "C", "message_id": "7"}]
    actions = replan_pending(pending, ADS, {at(16, 10)}, NOW, lambda row, new: (True, ""))
    assert actions[0]["why"] == "crowded"
    assert actions[0]["to"] not in {at(16), at(16, 30)}
    assert all(abs(actions[0]["to"] - other) >= timedelta(minutes=15) for other in (at(16), at(16, 30)))
    [moved] = replan_pending(pending, ADS, {at(16, 10), at(16), at(16, 30)}, NOW, lambda row, new: (True, ""))
    assert all(abs(moved["to"] - other) >= timedelta(minutes=15) for other in (at(16), at(16, 30)))
    assert moved["to"].date() == at(16).date()


def test_end_of_pause_is_never_moved_for_a_neighbour():
    pending = [
        {"publish_at": at(16), "status": "scheduled", "run_id": "A", "message_id": "1"},
        {"publish_at": at(16, 5), "status": "scheduled", "run_id": "B", "message_id": "2"},
    ]
    actions = replan_pending(pending, ADS, {at(16), at(16, 5)}, NOW, lambda row, new: (True, ""))
    assert [action["run_id"] for action in actions] == ["B"]


def test_late_ad_and_after_midnight_overwrites_are_planned():
    from newsagent.schedule import batch_slots

    night = DAY.replace(hour=0, minute=30)
    assert [slot["publish_at"] for slot in batch_slots(night, [{"time": DAY.replace(hour=1).isoformat(), "kind": "regular"}], set())] == [
        DAY.replace(hour=2),
        DAY.replace(hour=2, minute=30),
    ]
    yesterday_ad = [{"time": (DAY - timedelta(hours=1)).isoformat(), "kind": "regular"}]
    # 00:00 уже прошла к 00:05 — эту минуту заново не заполняем, остаётся только 00:30.
    assert [slot["publish_at"] for slot in batch_slots(DAY.replace(minute=5), yesterday_ad, set())] == [DAY.replace(minute=30)]


def test_stale_webhook_text_missing_from_the_channel_is_dropped(tmp_path, monkeypatch):
    from newsagent import channels

    monkeypatch.setattr(channels, "repo_root", lambda: tmp_path)
    now = at(12)
    channels.save_inbox(
        [
            {"text": "Реклама сегодня\n15:00", "message_at": now - timedelta(hours=2)},
            {"text": "Реклама сегодня еще\n20:00", "message_at": now - timedelta(minutes=2)},
            {"text": "Реклама сегодня  \n18:00", "message_at": now - timedelta(hours=3)},
        ]
    )
    channel = [{"text": "Реклама сегодня\n18:00", "message_at": now - timedelta(hours=3), "message_id": 9}]
    merged = channels._merge_inbox(channel, now=now)
    assert sorted(item["text"] for item in merged) == ["Реклама сегодня\n18:00", "Реклама сегодня еще\n20:00"]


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


def test_last_minute_replan_retries_after_temporary_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(ads_watch, "repo_root", lambda: tmp_path)
    conn = connect(tmp_path / "memory" / "news.db")
    set_slot_status(conn, at(15), "scheduled", "R1", "1")
    now = at(15) - timedelta(seconds=45)
    calls = []

    def move(row, new):
        calls.append(row["publish_at"])
        return len(calls) > 1, ""

    monkeypatch.setattr(ads_watch, "mover", lambda *args: move)
    assert ads_watch.sync(ADS, now=now)["moves"][0]["status"] == "failed"
    assert ads_watch.sync(ADS, now=now)["moves"][0]["status"] == "moved"
    assert read_json(tmp_path / "memory" / "day-ads.json")["items"] == ADS
