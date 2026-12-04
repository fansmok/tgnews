from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from newsagent import channels
from newsagent.memory import adopt_channel_slots, connect, occupied_slots, pending_slots, set_slot_status
from newsagent.schedule import batch_slots

MSK = ZoneInfo("Europe/Moscow")


def at(hour, minute=0, day=5):
    return datetime(2026, 12, day, hour, minute, tzinfo=MSK)


def test_fresh_vm_sees_morning_grid(tmp_path):
    """Вебхук на новой VM: news.db пустая, но утренняя отложка в канале — сетку заново не ставим."""
    conn = connect(tmp_path / "news.db")
    now = at(12, 5)
    morning = batch_slots(at(8, 30), [], set())
    regulars = [slot["publish_at"] for slot in morning if slot["reason"] == "regular"]
    assert len(regulars) == 4
    sent = [moment for moment in regulars if moment < now]
    scheduled = [(100 + index, moment) for index, moment in enumerate(regulars) if moment >= now]

    result = adopt_channel_slots(conn, scheduled, sent, now)

    assert result["added"] == 4
    assert {row["publish_at"] for row in pending_slots(conn, now)} == {moment for _, moment in scheduled}
    ads = [{"time": at(15).isoformat(), "kind": "regular"}]
    assert batch_slots(now, ads, occupied_slots(conn)) == batch_slots(now, ads, set(regulars))
    assert len(batch_slots(now, [], occupied_slots(conn))) == 0


def test_adopt_is_idempotent_and_tracks_manual_changes(tmp_path):
    conn = connect(tmp_path / "news.db")
    now = at(10)
    set_slot_status(conn, at(14, 10), "scheduled", "R-1", "7")
    set_slot_status(conn, at(17, 20), "scheduled", "R-2", "8")

    # 7 руками перенесён на 14:40, 8 руками удалён.
    result = adopt_channel_slots(conn, [(7, at(14, 40))], [], now)
    assert result == {"added": 0, "moved": 1, "dropped": 1}
    rows = {row["publish_at"]: row for row in pending_slots(conn, now)}
    assert list(rows) == [at(14, 40)]
    assert rows[at(14, 40)]["run_id"] == "R-1"

    assert adopt_channel_slots(conn, [(7, at(14, 40))], [], now) == {"added": 0, "moved": 0, "dropped": 0}


def test_sent_post_with_seconds_counts_as_its_minute(tmp_path):
    conn = connect(tmp_path / "news.db")
    adopt_channel_slots(conn, [], [at(13, 47).replace(second=12)], at(14))
    assert at(13, 47) in occupied_slots(conn)


def test_webhook_body_shapes():
    from newsagent.ads import message_from_webhook, payload_from_body

    now = at(14)
    for body in (
        "Реклама сегодня\n20:00",
        '{"context": "Реклама сегодня\\n20:00", "message_id": "55"}',
        '{"edited_channel_post": {"text": "Реклама сегодня\\n20:00", "date": 1764936000, "edit_date": 1764939600}}',
    ):
        item = message_from_webhook(payload_from_body(body), now)
        assert item["text"].endswith("20:00")
    edited = message_from_webhook(payload_from_body(body), now)
    assert int(edited["message_at"].timestamp()) == 1764939600


def test_web_preview_error_falls_back_to_telethon(monkeypatch):
    def broken(_username):
        raise RuntimeError("429 Too Many Requests")

    monkeypatch.setattr(channels, "inspect_public", broken)
    monkeypatch.setattr(channels, "read_inbox", lambda: [])
    monkeypatch.setattr(channels, "fetch_telethon", lambda _channel: [{"text": "20:00", "message_at": at(12), "message_id": 5}])
    for name, value in (("TELEGRAM_STRING_SESSION", "x"), ("TELEGRAM_API_ID", "1"), ("TELEGRAM_API_HASH", "h")):
        monkeypatch.setenv(name, value)

    messages, reader = channels.load_messages("ads_channel")

    assert reader == "telethon"
    assert messages[0]["text"] == "20:00"


def test_web_preview_error_without_other_readers_is_loud(monkeypatch):
    monkeypatch.setattr(channels, "inspect_public", lambda _username: (_ for _ in ()).throw(RuntimeError("502")))
    for name in ("TELEGRAM_STRING_SESSION", "TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match="не прочитан"):
        channels.load_messages("ads_channel")
