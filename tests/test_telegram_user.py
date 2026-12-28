import asyncio
import time

from newsagent import telegram_user


def test_transport_order_prefers_http_on_auto(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TRANSPORT", raising=False)
    monkeypatch.delenv("CURSOR_AGENT", raising=False)
    assert telegram_user.transports() == ["http", "tcp"]
    monkeypatch.setenv("TELEGRAM_TRANSPORT", "tcp")
    assert telegram_user.transports() == ["tcp"]


def test_http_pool_posts_independently_and_queues_bodies():
    class FakeResponse:
        def __init__(self, body):
            self.content = body

        def raise_for_status(self):
            return None

    class FakeHttp:
        def __init__(self):
            self.release = asyncio.Event()

        async def post(self, url, content):
            if content == b"held":
                await self.release.wait()
            return FakeResponse(b"reply:" + content)

    async def scenario():
        conn = telegram_user.ConnectionHttpPool.__new__(telegram_user.ConnectionHttpPool)
        conn._http = FakeHttp()
        conn._url = "http://example/api"
        conn._inbox = asyncio.Queue()
        conn._posts = set()
        held = asyncio.ensure_future(conn._post(b"held"))
        quick = asyncio.ensure_future(conn._post(b"quick"))
        first = await asyncio.wait_for(conn._recv(), 1)
        conn._http.release.set()
        second = await asyncio.wait_for(conn._recv(), 1)
        await asyncio.gather(held, quick)
        return first, second

    first, second = asyncio.run(scenario())
    assert first == b"reply:quick"
    assert second == b"reply:held"


def test_hung_http_connect_falls_through_to_tcp(monkeypatch):
    calls = []

    class Fake:
        def __init__(self, transport):
            self.transport = transport
            self.connected = False

        def connect(self):
            calls.append(self.transport)
            if self.transport == "http":
                time.sleep(2)
            self.connected = True

        def is_connected(self):
            return self.connected

        def is_user_authorized(self):
            return True

        def disconnect(self):
            self.connected = False

    monkeypatch.setattr(telegram_user, "CONNECT_DEADLINE", 0.3)
    monkeypatch.setattr(telegram_user, "_client", lambda transport, session=None: Fake(transport))
    monkeypatch.delenv("TELEGRAM_TRANSPORT", raising=False)
    monkeypatch.delenv("CURSOR_AGENT", raising=False)
    client = telegram_user.connect_user(session="", attempts=1)
    assert calls == ["http", "tcp"]
    assert client.transport == "tcp"
