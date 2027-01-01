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


def test_likely_failed_before_delivery():
    assert publish._likely_failed_before_delivery({"detail": "Telegram HTTP 502"})
    assert not publish._likely_failed_before_delivery({"detail": "Telegram request failed: ReadTimeout"})


def test_gateway_error_before_ack_clears_slot_for_retry(ready, monkeypatch):
    import hashlib
    import os

    from newsagent.runtime import channel_env

    conn = connect(ready.parents[1] / "news.db")
    story = read_json(ready / "story.json")
    assert publish.reserve_story(conn, story)
    publish.set_slot_status(conn, WHEN, "delivery_unknown", ready.name)
    chat = channel_env("NEWS_CHANNEL_ID")
    backend = os.environ["".join(("PUBLISH", "_", "BACKEND"))].strip()
    result = {
        "publish_at": iso(WHEN),
        "status": "delivery_unknown",
        "backend": backend,
        "channel_hash": hashlib.sha256(chat.encode()).hexdigest(),
        "detail": "Telegram HTTP 502",
    }
    write_json(ready / "publish-result.json", result)
    tg_mod = next(
        sys.modules[name]
        for name in sys.modules
        if name.startswith("newsagent.telegram_") and hasattr(sys.modules[name], "channel_posts")
    )
    monkeypatch.setattr(tg_mod, "channel_posts", lambda _: [])
    assert publish.recover_delivery(ready, result) == 1
    assert not (ready / "publish-result.json").exists()
    assert WHEN not in occupied_slots(conn)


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
    if status == "delivery_unknown":
        assert result["needs_reconciliation"][0]["publish_at"] == iso(WHEN) and not result.get("unfilled")
    elif status != "dry_run":
        assert result["unfilled"][0]["publish_at"] == iso(WHEN)


def test_critic_sees_exact_cutoff_and_cannot_sign_a_changed_version(ready, monkeypatch):
    folder = ready
    (folder / "critic.json").unlink()
    write_json(folder / "slot-plan.json", {"publish_at": iso(NOW + timedelta(minutes=30, seconds=1))})
    brief = pipeline.write_critic_brief(folder).read_text()
    assert "1801 с" in brief and "вне окна" in brief
    version = brief.splitlines()[0].split()[-1]
    command = ["test", "--run-dir", str(folder), "--verdict", "PASS", "--review", version]
    monkeypatch.setattr(sys, "argv", command + ["--issue", "не уверен"])
    assert critic_verdict.main() == 1
    monkeypatch.setattr(sys, "argv", command + ["--target", "fn-copy"])
    assert critic_verdict.main() == 1
    monkeypatch.setattr(sys, "argv", command)
    write_json(folder / "voice.json", {"comment": "⚡ — да"})
    assert critic_verdict.main() == 1 and not (folder / "critic.json").exists()


def test_critic_can_request_just_a_voice_revision(ready, monkeypatch):
    version = pipeline.write_critic_brief(ready).read_text().splitlines()[0].split()[-1]
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(ready), "--verdict", "REWORK",
                                     "--review", version, "--target", "fn-copy", "--voice-only", "--issue", "смех под согласием"])
    assert critic_verdict.main() == 0
    assert read_json(ready / "critic.json")["voice_only"] and not critic_approved(ready)


def test_second_prepare_with_matching_pass_only_validates(ready, monkeypatch):
    monkeypatch.setattr(pipeline, "_channel_snapshot", lambda: (set(), []))
    calls = []

    def run(script, *args):
        calls.append(script)
        assert script == "validate_post.py"
        return validate_post.main(), ""

    monkeypatch.setattr(pipeline, "run", run)
    result, code = pipeline.produce_run(str(ready))
    assert code == 0 and result["status"] == "approved"
    assert calls == ["validate_post.py"]


def test_changed_approval_goes_back_to_critic_without_another_cover(ready, monkeypatch, capsys):
    write_json(ready / "voice.json", {"comment": None, "reason": "review"})
    monkeypatch.setattr(pipeline, "_read_plan", lambda: {"prepared": [str(ready)]})
    monkeypatch.setattr(pipeline, "_replace_failed", lambda rel: pytest.fail("unnecessary replacement"))

    def run(script, *args):
        assert script == "validate_post.py"
        monkeypatch.setattr(sys, "argv", ["validate_post", *args])
        code = validate_post.main()
        return code, capsys.readouterr().out.strip()

    monkeypatch.setattr(pipeline, "run", run)
    assert pipeline.stage_release(None) == 0
    assert '"status":"needs_critic"' in capsys.readouterr().out
    assert (ready / "critic-brief.md").exists() and not (ready / "critic.json").exists()


def test_new_ad_during_final_wait_blocks_live_send(ready, monkeypatch):
    current = [WHEN - timedelta(seconds=8)]
    monkeypatch.setattr(publish, "now_msk", lambda: current[0])

    def new_ad(seconds):
        assert seconds == 8
        current[0] = WHEN
        write_json(ready.parents[1] / "day-ads.json", {"items": [{"time": iso(WHEN)}]})

    monkeypatch.setattr(publish.time, "sleep", new_ad)
    assert publish.main() == 1
    assert read_json(ready / "publish-result.json")["status"] == "abort_slot_in_pause"


def test_cancelled_ad_cannot_trigger_a_live_overwrite(ready):
    write_json(ready / "slot-plan.json", {"publish_at": iso(WHEN), "reason": "ad_overwrite"})
    write_json(ready / "ads.json", {"items": [{"time": iso(WHEN - timedelta(hours=1))}]})
    write_json(ready.parents[1] / "day-ads.json", {"items": []})
    assert publish.main() == 1
    assert read_json(ready / "publish-result.json")["status"] == "abort_ad_changed"


@pytest.mark.parametrize("minutes", [-10, 12])
def test_nearby_scheduled_post_blocks_another_schedule(ready, monkeypatch, minutes):
    posts = [{"date": WHEN + timedelta(minutes=minutes), "text": "Новости другой команды", "scheduled": True, "id": 7}]
    monkeypatch.setattr(telegram_user, "channel_posts", lambda _: posts)
    assert publish.main() == 1
    assert read_json(ready / "publish-result.json")["status"] == "abort_too_close"


@pytest.mark.parametrize("subtype", ["lineup", "results"])
def test_match_only_visible_in_infographic_is_rejected_before_paid_work(ready, monkeypatch, subtype):
    story = read_json(ready / "story.json")
    story.update(action="news", image_facts={"subtype": subtype}, published_at=iso(WHEN - timedelta(minutes=30, seconds=1)))
    write_json(ready / "story.json", story)
    assert machine_check(ready)["checks"]["stale"]["status"] == "FAIL"
    monkeypatch.setattr(pipeline, "_channel_snapshot", lambda: (set(), []))
    monkeypatch.setattr(pipeline, "_prepare_photo", lambda _: {"problems": []})
    monkeypatch.setattr(pipeline, "_write_copy", lambda _: pytest.fail("paid copy"))
    monkeypatch.setattr(pipeline, "design_chain", lambda *_: pytest.fail("paid picture"))
    result, code = pipeline.produce_run(str(ready))
    assert code == 2 and result["reason"] == "match_at_slot"
    story.update(published_at=iso(WHEN - timedelta(minutes=30)))
    write_json(ready / "story.json", story)
    assert machine_check(ready)["checks"]["stale"]["status"] == "PASS"


def test_postponement_does_not_schedule_an_expired_result(ready, monkeypatch):
    conn = connect(ready.parents[1] / "news.db")
    story = read_json(ready / "story.json")
    write_json(ready / "story.json", {**story, "action": "result"})
    row = {"message_id": "7", "publish_at": WHEN, "status": "scheduled", "run_id": ready.name}
    monkeypatch.setattr(ads_watch, "user_ready", lambda: True)
    monkeypatch.setattr(ads_watch, "reschedule_user", lambda *a: pytest.fail("stale schedule"))
    dropped = []
    monkeypatch.setattr(telegram_user, "delete_messages", lambda chat, ids, scheduled: dropped.extend(ids))
    ok, detail = ads_watch.mover(conn, "@example")(row, WHEN + timedelta(minutes=10))
    assert not ok and dropped == [7] and "match_at_slot" in detail
    assert read_json(ready / "publish-result.json")["status"] == "skipped"


def test_successful_postponement_with_lost_reply_is_not_deleted(ready, monkeypatch):
    conn = connect(ready.parents[1] / "news.db")
    row = {"message_id": "7", "publish_at": WHEN, "status": "scheduled", "run_id": ready.name}
    ads_watch.set_slot_status(conn, WHEN, "scheduled", ready.name, "7")
    new = WHEN + timedelta(hours=1)

    def accepted_then_timeout(*args):
        raise httpx.ReadTimeout("offline")

    monkeypatch.setattr(ads_watch, "user_ready", lambda: True)
    monkeypatch.setattr(ads_watch, "reschedule_user", accepted_then_timeout)
    monkeypatch.setattr(telegram_user, "channel_posts", lambda _: [{"scheduled": True, "date": new, "id": 7}])
    monkeypatch.setattr(telegram_user, "delete_messages", lambda *a, **k: pytest.fail("unexpected deletion"))
    assert ads_watch.mover(conn, "@example")(row, new)[0]
    assert occupied_slots(conn) == {new}


def test_bot_queue_does_not_retry_after_timeout(ready, monkeypatch):
    conn = connect(ready.parents[1] / "news.db")
    ads_watch.set_slot_status(conn, WHEN, "queued", ready.name)
    entry = {"run_dir": str(ready), "publish_at": iso(WHEN), "url": read_json(ready / "story.json")["url"]}
    monkeypatch.setattr(ads_watch, "now_msk", lambda: WHEN)
    calls = []

    def timeout(*args):
        calls.append(1)
        assert read_json(ready / "publish-result.json")["status"] == "delivery_unknown"
        raise httpx.ReadTimeout("offline")

    monkeypatch.setattr(ads_watch, "send_bot", timeout)
    assert ads_watch._send_entry(entry)[0] == ads_watch._send_entry(entry)[0] == "delivery_unknown"
    assert calls == [1] and occupied_slots(conn) == {WHEN}


def test_queue_rejects_changed_photo(ready, monkeypatch):
    conn = connect(ready.parents[1] / "news.db")
    ads_watch.set_slot_status(conn, WHEN, "queued", ready.name)
    (ready / "designed.jpg").write_bytes(b"changed")
    monkeypatch.setattr(ads_watch, "send_bot", lambda *a: pytest.fail("unapproved send"))
    entry = {"run_dir": str(ready), "publish_at": iso(WHEN), "url": read_json(ready / "story.json")["url"]}
    assert ads_watch._send_entry(entry)[0] == "failed"


def test_replan_before_outbox_lock(ready, monkeypatch):
    steps = []
    monkeypatch.setattr(ads_watch.outbox, "queued_runs", lambda: {ready.name})
    monkeypatch.setattr(ads_watch, "current_ads", lambda: ([], "fake"))
    monkeypatch.setattr(ads_watch, "sync", lambda *a, **k: steps.append("replan"))

    def dispatch(*args, blocked, **kwargs):
        steps.append("dispatch")
        blocked(WHEN)
        return []

    monkeypatch.setattr(ads_watch.outbox, "dispatch", dispatch)
    ads_watch.flush_outbox()
    assert steps == ["replan", "dispatch"]
