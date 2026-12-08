import importlib.util
import sys
from pathlib import Path

import httpx

from newsagent.runtime import write_json


def _publish_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "publish.py"
    spec = importlib.util.spec_from_file_location("publish_script", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_publish_is_idempotent_after_message_id_exists(tmp_path, monkeypatch, capsys):
    publish = _publish_module()
    write_json(tmp_path / "publish-result.json", {"status": "sent", "message_id": "123"})
    monkeypatch.setattr(sys, "argv", ["publish.py", "--run-dir", str(tmp_path)])
    assert publish.main() == 0
    assert "already_published message_id=123" in capsys.readouterr().out


def test_same_minute_keeps_the_earlier_scheduled_post():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    publish = _publish_module()
    msk = ZoneInfo("Europe/Moscow")
    when = datetime(2026, 12, 9, 0, 45, tzinfo=msk)
    title = "Сафонов теперь стоит 35 млн евро. Это новый рекорд для российских футболистов"
    posts = [
        {"id": 10, "text": title, "date": when, "scheduled": True},
        {"id": 11, "text": title + "\nАбзац", "date": when, "scheduled": True},
    ]
    assert publish.classify_extra(11, posts[1]["text"], when, posts)[:2] == ("drop_self_minute", [10])
    assert publish.classify_extra(10, title, when, posts)[:2] == ("drop_others", [11])
    assert publish.minute_owner(posts, when)["id"] == 10


def test_same_title_already_in_the_feed_drops_the_new_copy():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    publish = _publish_module()
    msk = ZoneInfo("Europe/Moscow")
    morning = datetime(2026, 12, 8, 10, 0, tzinfo=msk)
    night = datetime(2026, 12, 9, 0, 45, tzinfo=msk)
    title = "Сафонов теперь стоит 35 млн евро. Это новый рекорд для российских футболистов"
    posts = [
        {"id": 5, "text": title, "date": morning, "scheduled": False},
        {"id": 20, "text": title, "date": night, "scheduled": True},
    ]
    assert publish.classify_extra(20, title, night, posts)[:2] == ("drop_self_story", [5])


def test_different_story_at_another_minute_stays():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    publish = _publish_module()
    msk = ZoneInfo("Europe/Moscow")
    morning = datetime(2026, 12, 8, 10, 0, tzinfo=msk)
    night = datetime(2026, 12, 9, 0, 45, tzinfo=msk)
    posts = [
        {"id": 5, "text": "Сафонову прилетела порция комплиментов от Луиса Энрике", "date": morning, "scheduled": False},
        {"id": 20, "text": "Сафонов теперь стоит 35 млн евро. Это новый рекорд для российских футболистов", "date": night, "scheduled": True},
    ]
    assert publish.classify_extra(20, posts[1]["text"], night, posts)[0] == "keep"


def test_schedule_matches_future_slot():
    publish = _publish_module()
    from datetime import datetime
    from zoneinfo import ZoneInfo

    msk = ZoneInfo("Europe/Moscow")
    target = datetime(2026, 11, 3, 18, 0, tzinfo=msk)
    assert publish.schedule_matches(int(target.timestamp()), target)
    assert not publish.schedule_matches(int(target.timestamp()) - 3600, target)


def test_has_custom_emoji_detects_entities():
    publish = _publish_module()
    assert publish.has_custom_emoji({"entities": [{"type": "custom_emoji", "custom_emoji_id": "1"}]})
    assert not publish.has_custom_emoji({"entities": [{"type": "bold"}]})


def test_publish_error_never_exposes_bot_token(monkeypatch):
    publish = _publish_module()
    token = "123456:abcdefghijklmnopqrstuvwxyz"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    request = httpx.Request("POST", f"https://api.telegram.org/bot{token}/sendPhoto")
    error = httpx.RequestError(f"request to {request.url} failed", request=request)
    detail = publish.safe_error(error)
    assert token not in detail
    assert detail == "Telegram request failed: RequestError"

