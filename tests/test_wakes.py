import base64
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from newsagent.runtime import iso
from newsagent.wakes import arm_wakes

MSK = ZoneInfo("Europe/Moscow")


class _Response:
    def __init__(self, body: bytes, status: int = 202):
        self.status = status
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._body


def test_missing_secrets_do_not_call_the_network(monkeypatch):
    monkeypatch.delenv("QSTASH_TOKEN", raising=False)
    monkeypatch.delenv("CURSOR_AUTOMATION_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("CURSOR_AUTOMATION_WEBHOOK_TOKEN", raising=False)
    called = []
    monkeypatch.setattr("newsagent.wakes.urllib.request.urlopen", lambda *args, **kwargs: called.append(args))
    moment = datetime.now(MSK) + timedelta(hours=3)
    result = arm_wakes([moment])
    assert result["scheduler"] == "unarmed"
    assert result["wakes"]
    assert called == []


def test_each_future_minute_is_published_once(monkeypatch):
    monkeypatch.setenv("QSTASH_TOKEN", "qstash-secret")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_TOKEN", "hook-secret")
    moment = (datetime.now(MSK) + timedelta(hours=4)).replace(second=0, microsecond=0)
    seen = []

    def fake_open(request, timeout=0):
        seen.append(request)
        if request.get_method() == "GET":
            return _Response(b'{"events":[]}', status=200)
        return _Response(b"{}")

    monkeypatch.setattr("newsagent.wakes.urllib.request.urlopen", fake_open)
    result = arm_wakes([moment, moment])
    posts = [item for item in seen if item.get_method() == "POST"]
    assert result["scheduler"] == "armed"
    assert len(posts) == 1
    request = posts[0]
    assert request.get_header("Upstash-not-before") == str(int(moment.timestamp()))
    dedup = request.get_header("Upstash-deduplication-id")
    assert dedup.startswith(moment.strftime("news-wake-%Y%m%dT%H%M-"))
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_URL", "https://example.test/new-account")
    arm_wakes([moment])
    assert seen[-1].get_header("Upstash-deduplication-id") != dedup
    assert request.get_header("Upstash-retries") == "0"
    assert request.full_url == "https://qstash.upstash.io/v2/publish/https://example.test/hook"
    assert b"hook-secret" not in request.data
    assert b"qstash-secret" not in request.data


def test_a_wake_already_waiting_is_not_published_again(monkeypatch):
    monkeypatch.setenv("QSTASH_TOKEN", "qstash-secret")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_TOKEN", "hook-secret")
    moment = (datetime.now(MSK) + timedelta(hours=2)).replace(second=0, microsecond=0)
    body = base64.b64encode(json.dumps({"source": "wake", "prepare_at": iso(moment)}).encode())
    logs = {
        "events": [
            {
                "messageId": "msg-old",
                "state": "DELIVERED",
                "body": body.decode(),
            },
            {
                "messageId": "msg-wait",
                "state": "CREATED",
                "nextDeliveryTime": int(moment.timestamp() * 1000),
                "body": body.decode(),
            },
        ]
    }
    seen = []

    def fake_open(request, timeout=0):
        seen.append(request)
        return _Response(json.dumps(logs).encode(), status=200)

    monkeypatch.setattr("newsagent.wakes.urllib.request.urlopen", fake_open)
    result = arm_wakes([moment])
    assert result["scheduler"] == "armed"
    assert result["armed"] == [iso(moment)]
    assert [item.get_method() for item in seen] == ["GET"]


def test_unreadable_qstash_log_does_not_publish_again(monkeypatch):
    monkeypatch.setenv("QSTASH_TOKEN", "qstash-secret")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_TOKEN", "hook-secret")
    moment = (datetime.now(MSK) + timedelta(hours=2)).replace(second=0, microsecond=0)
    seen = []

    def fake_open(request, timeout=0):
        seen.append(request)
        raise OSError("logs down")

    monkeypatch.setattr("newsagent.wakes.urllib.request.urlopen", fake_open)
    result = arm_wakes([moment])
    assert result["scheduler"] == "failed"
    assert [item.get_method() for item in seen] == ["GET"]


def test_pending_wake_on_the_second_log_page_is_kept(monkeypatch):
    monkeypatch.setenv("QSTASH_TOKEN", "qstash-secret")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_TOKEN", "hook-secret")
    moment = (datetime.now(MSK) + timedelta(hours=3)).replace(second=0, microsecond=0)
    body = base64.b64encode(json.dumps({"source": "wake", "prepare_at": iso(moment)}).encode()).decode()
    pages = {
        "": {
            "cursor": "page-2",
            "events": [{"messageId": "msg-done", "state": "DELIVERED", "body": body}],
        },
        "page-2": {
            "events": [
                {
                    "messageId": "msg-wait",
                    "state": "CREATED",
                    "nextDeliveryTime": int(moment.timestamp() * 1000),
                    "body": body,
                }
            ]
        },
    }
    seen = []

    def fake_open(request, timeout=0):
        seen.append(request)
        url = request.full_url
        cursor = "page-2" if "cursor=page-2" in url else ""
        return _Response(json.dumps(pages[cursor]).encode(), status=200)

    monkeypatch.setattr("newsagent.wakes.urllib.request.urlopen", fake_open)
    result = arm_wakes([moment])
    assert result["scheduler"] == "armed"
    assert [item.get_method() for item in seen] == ["GET", "GET"]


def test_latest_delivered_event_is_not_treated_as_waiting(monkeypatch):
    monkeypatch.setenv("QSTASH_TOKEN", "qstash-secret")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_TOKEN", "hook-secret")
    moment = (datetime.now(MSK) + timedelta(hours=2)).replace(second=0, microsecond=0)
    body = base64.b64encode(json.dumps({"source": "wake", "prepare_at": iso(moment)}).encode()).decode()
    logs = {
        "events": [
            {"messageId": "msg-wait", "state": "CREATED", "time": 100, "nextDeliveryTime": int(moment.timestamp() * 1000), "body": body},
            {"messageId": "msg-wait", "state": "DELIVERED", "time": 200, "body": body},
        ]
    }
    seen = []

    def fake_open(request, timeout=0):
        seen.append(request)
        if request.get_method() == "GET":
            return _Response(json.dumps(logs).encode(), status=200)
        return _Response(b"{}")

    monkeypatch.setattr("newsagent.wakes.urllib.request.urlopen", fake_open)
    result = arm_wakes([moment])
    assert result["scheduler"] == "armed"
    assert [item.get_method() for item in seen] == ["GET", "POST"]


def test_wake_due_in_seconds_is_not_lost(monkeypatch):
    now = datetime(2026, 12, 5, 13, 29, 50, tzinfo=MSK)
    monkeypatch.setattr("newsagent.wakes.now_msk", lambda: now)
    monkeypatch.delenv("QSTASH_TOKEN", raising=False)
    wake = now + timedelta(seconds=10)
    assert arm_wakes([wake])["wakes"] == [iso(wake)]


def test_malformed_log_entry_does_not_break_other_wakes(monkeypatch):
    from newsagent import wakes
    rows = [
        {"messageId": "1", "state": "ACTIVE", "body": "W10="},
        {"messageId": "2", "time": "bad", "state": "ACTIVE"},
        {"messageId": "3", "state": "ACTIVE", "body": '{"source":"wake","prepare_at":"2026-12-05T14:00:00+03:00"}'},
    ]
    monkeypatch.setattr(wakes, "_log_rows", lambda _: rows)
    assert wakes._pending_stamps("test") == {"20261205T1400"}
