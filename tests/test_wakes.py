from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from newsagent.wakes import arm_wakes

MSK = ZoneInfo("Europe/Moscow")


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

    class Response:
        status = 202

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"{}"

    def fake_open(request, timeout=0):
        seen.append(request)
        return Response()

    monkeypatch.setattr("newsagent.wakes.urllib.request.urlopen", fake_open)
    result = arm_wakes([moment, moment])
    assert result["scheduler"] == "armed"
    assert len(seen) == 1
    request = seen[0]
    assert request.get_header("Upstash-not-before") == str(int(moment.timestamp()))
    assert request.get_header("Upstash-deduplication-id") == moment.strftime("news-wake-%Y%m%dT%H%M")
    assert request.full_url == "https://qstash.upstash.io/v2/publish/https://example.test/hook"
    assert b"hook-secret" not in request.data
    assert b"qstash-secret" not in request.data
