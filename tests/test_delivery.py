"""Полный проход контрольных точек с локальной БД и подменённым транспортом."""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image, ImageDraw

from newsagent import ads_watch, runtime, telegram_user
from newsagent.checks import critic_approved, machine_check
from newsagent.memory import connect, occupied_slots, try_lock_slot
from newsagent.runtime import MSK, iso, read_json, write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import critic_verdict
import pipeline
import publish
import review_photo
import validate_post

NOW = datetime.now(MSK).replace(hour=10, minute=0, second=0, microsecond=0)
WHEN = NOW + timedelta(minutes=25)


@pytest.fixture
def ready(tmp_path, monkeypatch):
    folder = tmp_path / "memory" / "runs" / "R-test"
    for module in (publish, pipeline, ads_watch):
        monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
        monkeypatch.setattr(module, "now_msk", lambda: NOW)
    monkeypatch.setattr(runtime, "_OFFSET", timedelta())
    monkeypatch.setenv("PUBLISH_ALLOW", "yes")
    monkeypatch.setenv("PUBLISH_BACKEND", "user")
    monkeypatch.setenv("NEWS_CHANNEL_ID", "@example")
    monkeypatch.setattr(telegram_user, "channel_posts", lambda _: [])
    monkeypatch.setattr(publish, "send_user", lambda *a, **k: pytest.fail("unexpected user send"))
    monkeypatch.setattr(publish, "send_bot", lambda *a, **k: pytest.fail("unexpected bot send"))
    monkeypatch.setattr(publish.time, "sleep", lambda _: None)
    title = "Клуб продлил контракт с тренером до 2028 года"
    for name, value in {
        "context": {"run_id": folder.name},
        "ads": {"items": []},
        "story": {"title": title, "url": "https://t.me/sample/1", "source_kind": "telegram",
                  "published_at": iso(NOW), "action": "contract"},
        "copy": {"title": title, "paragraphs": []},
        "photo": {"status": "ok", "file": "photo.jpg", "width": 600, "height": 600},
        "design": {"status": "ok", "file": "designed.jpg", "width": 600, "height": 600, "engine": "test"},
        "emoji": {"title_emoji": {"set_name": "unicode_fallback", "fallback": "⚽"}},
        "voice": {"comment": None},
        "memory-decision": {"duplicate": False},
        "slot-plan": {"publish_at": iso(WHEN), "reason": "regular", "batch_defer": True},
    }.items():
        write_json(folder / f"{name}.json", value)
    image = Image.new("RGB", (600, 600), "white")
    ImageDraw.Draw(image).rectangle((20, 20, 580, 420), fill="darkgreen")
    image.save(folder / "photo.jpg")
    image.save(folder / "designed.jpg")
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(folder)])
    assert review_photo.main() == validate_post.main() == 0
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(folder), "--verdict", "PASS"])
    assert critic_verdict.main() == 0 and critic_approved(folder)
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(folder), "--require-critic"])
    assert validate_post.main() == 0
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(folder)])
    return folder


def test_dry_run_never_sends_or_moves_a_scheduled_post(ready, monkeypatch):
    monkeypatch.setenv("PUBLISH_ALLOW", "no")
    assert publish.main() == 0
    assert read_json(ready / "publish-result.json")["status"] == "dry_run"
    monkeypatch.setattr(ads_watch, "reschedule_user", lambda *a: pytest.fail("moved in dry run"))
    monkeypatch.setattr(ads_watch, "user_ready", lambda: True)
    row = {"publish_at": WHEN, "status": "scheduled", "message_id": "5"}
    assert not ads_watch.mover(None, "@example")(row, WHEN + timedelta(hours=1))[0]
    monkeypatch.setattr(ads_watch.outbox, "dispatch", lambda *a: pytest.fail("sent in dry run"))
    assert ads_watch.flush_outbox() == []


@pytest.mark.parametrize("filename", ["designed.jpg", "caption.json", "story.json"])
def test_pass_expires_when_post_changes(ready, filename):
    target = ready / filename
    target.write_bytes(target.read_bytes() + b" ")
    assert not critic_approved(ready)
    assert publish.main() == 1


def test_hour_change_invalidates_match_but_not_ordinary_post(ready):
    story = read_json(ready / "story.json")
    write_json(ready / "slot-plan.json", {"publish_at": iso(WHEN + timedelta(minutes=6)), "reason": "regular"})
    assert machine_check(ready)["status"] == "PASS"
    write_json(ready / "story.json", {**story, "action": "lineup"})
    assert machine_check(ready)["checks"]["stale"]["status"] == "FAIL"


def test_numbers_from_picture_allowed_in_caption_but_not_invented(ready):
    write_json(ready / "copy.json", {"title": "У клуба 47 очков"})
    assert machine_check(ready)["checks"]["source_numbers"]["status"] == "FAIL"
    story = read_json(ready / "story.json")
    write_json(ready / "story.json", {**story, "image_facts": {"facts": ["Клуб | 47"]}})
    assert machine_check(ready)["checks"]["source_numbers"]["status"] == "PASS"


def test_blackout_at_last_check(ready):
    write_json(ready.parents[1] / "day-ads.json", {"items": [{"time": iso(NOW), "kind": "regular"}]})
    assert publish.main() == 1
    assert read_json(ready / "publish-result.json")["status"] == "abort_slot_in_pause"


def test_minute_and_wait_boundary():
    ts = int(WHEN.timestamp())
    assert publish.schedule_matches(ts + 59, WHEN)
    assert not publish.schedule_matches(ts - 1, WHEN)
    assert not publish.schedule_matches(ts + 60, WHEN)
    assert publish.resolve_mode({"batch_defer": True}, WHEN, "regular", [], WHEN - timedelta(seconds=5)) == "wait_then_send"
    assert publish.resolve_mode({}, WHEN, "regular", [], WHEN + timedelta(seconds=21)) == "abort_too_late"


def test_successful_schedule_is_idempotent(ready, monkeypatch):
    sends = []

    def send(chat, path, text, entities, when):
        sends.append(when)
        return SimpleNamespace(id=12, date=when)

    monkeypatch.setattr(publish, "send_user", send)
    assert publish.main() == publish.main() == 0
    assert sends == [WHEN]
    result = read_json(ready / "publish-result.json")
    assert result["status"] == "scheduled" and result["message_id"] == "12"


@pytest.mark.parametrize("live", [True, False])
def test_timeout_after_send_recovers_without_resending(ready, monkeypatch, live):
    moment = NOW if live else WHEN
    write_json(ready / "slot-plan.json", {"publish_at": iso(moment), "reason": "regular"})
    visible = []
    sends = []

    def accepted_then_timeout(chat, path, text, entities, when):
        assert read_json(ready / "publish-result.json")["status"] == "delivery_unknown"
        sends.append(when)
        visible.append({"id": 14, "text": text, "scheduled": not live, "date": moment})
        raise TimeoutError()

    monkeypatch.setattr(publish, "send_user", accepted_then_timeout)
    assert publish.main() == 1
    conn = connect(ready.parents[1] / "news.db")
    assert moment in occupied_slots(conn)
    assert not try_lock_slot(conn, moment, "another")
    assert pipeline._replace_failed(str(ready))["status"] == "slot_busy"
    assert publish.main() == 1
    monkeypatch.setattr(telegram_user, "channel_posts", lambda _: visible)
    assert publish.main() == publish.main() == 0
    assert sends == [None if live else WHEN]
    result = read_json(ready / "publish-result.json")
    assert result["message_id"] == "14" and result["status"] == ("sent" if live else "scheduled")


def test_bot_read_timeout_never_retries(ready, monkeypatch):
    monkeypatch.setenv("PUBLISH_BACKEND", "bot")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    write_json(ready / "slot-plan.json", {"publish_at": iso(NOW), "reason": "regular"})
    sends = []

    def send(*args, **kwargs):
        sends.append(1)
        raise httpx.ReadTimeout("test-token")

    monkeypatch.setattr(publish, "send_bot", send)
    assert publish.main() == publish.main() == 1
    assert sends == [1]
    result = read_json(ready / "publish-result.json")
    assert result["status"] == "delivery_unknown" and "test-token" not in result["detail"]


def test_no_channel_read_means_no_send(ready, monkeypatch):
    def offline(chat):
        raise ConnectionError("offline")

    monkeypatch.setattr(telegram_user, "channel_posts", offline)
    assert publish.main() == 1
    assert read_json(ready / "publish-result.json")["status"] == "channel_unavailable"


@pytest.mark.parametrize("status", ["delivery_unknown", "channel_unavailable", "error", "dry_run"])
def test_channel_error_does_not_spend_credits_on_replacements(ready, monkeypatch, status):
    monkeypatch.setattr(pipeline, "_read_plan", lambda: {"prepared": [str(ready)]})
    monkeypatch.setattr(pipeline, "finish_runs", lambda _: {})
    monkeypatch.setattr(pipeline, "publish_run", lambda _: ({"status": status}, int(status != "dry_run")))
    monkeypatch.setattr(pipeline, "_replace_failed", lambda _: pytest.fail("paid retry"))
    monkeypatch.setattr(pipeline, "emit", lambda payload, code: payload)
    result = pipeline.stage_release(None)
    assert result["published"] == 0
    assert result["posts"][0]["status"] == status
