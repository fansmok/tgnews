"""Закрытые источники, фото и изоляция автоматизаций. Telegram заменён локальным клиентом."""
from __future__ import annotations

import io
import json
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace as Obj

import pytest
from PIL import Image
from telethon.tl import types

from newsagent import channel, channels, private_news, runtime, telegram_user
from newsagent.feeds import dedupe_batch
from newsagent.profiles import source_rows
from newsagent.runtime import MSK, read_json, write_json
from newsagent.telegram_ids import chat_address, private_id, source_address

ROOT = runtime.repo_root()
sys.path.insert(0, str(ROOT / "scripts"))
import automation
import fetch_news
import fetch_photo
import ingest_ad
import telethon_ping

NOW = datetime(2026, 10, 20, 16, tzinfo=MSK)
CHAT = "-1001234567890"
URL = "https://t.me/c/1234567890/42"
TEXT = "Игрок клуба КХЛ продлил контракт с командой до конца следующего сезона"


@pytest.fixture(autouse=True)
def scoped(monkeypatch, tmp_path):
    runtime.profile_id.cache_clear()
    monkeypatch.setenv("TGNEWS_PROFILE", "hockey")
    monkeypatch.setattr(channel, "_CACHE", None)
    monkeypatch.setattr(runtime, "_OFFSET", timedelta())
    monkeypatch.setattr(fetch_news, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(channels, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(private_news, "user_ready", lambda: True)
    yield
    runtime.profile_id.cache_clear()


def message(mid, caption=TEXT, group=None, **flags):
    return Obj(id=mid, message=caption, date=NOW, grouped_id=group, views=17,
               media=types.MessageMediaPhoto(photo=Obj(id=mid + 1000)), **flags)


class Client:
    def __init__(self):
        self.posts = [message(43, "", 333), message(42, TEXT, 333)]
        self.entity = Obj(broadcast=True, left=False, creator=True, id=1234567890)
        self.downloads = []
        self.disconnected = 0

    def get_input_entity(self, address):
        return address

    def get_entity(self, peer):
        if peer == "@forbidden":
            raise PermissionError()
        return self.entity

    def iter_messages(self, entity, limit):
        return self.posts[:limit]

    def get_messages(self, entity, ids=None, limit=None):
        return [m for m in self.posts if not ids or m.id in ids]

    def download_media(self, msg, file):
        self.downloads.append(msg.id)
        if msg.id != 42:
            Image.effect_noise((600, 600), 65).convert("RGB").save(file, format="JPEG", quality=90)

    def disconnect(self):
        self.disconnected += 1

    def __call__(self, request):
        return Obj(messages=[])


@pytest.fixture
def client(monkeypatch):
    client = Client()
    monkeypatch.setattr(telegram_user, "connect_user", lambda: client)
    return client


def setup_source(monkeypatch):
    monkeypatch.setenv("TG_SOURCE_ICE_HOCKEY", URL)
    channel.load()["sources"] = ["private:ice"]
    sources = channel.sources()
    posts, errors = fetch_news.fetch_channels(sources)
    assert not errors, errors
    items = fetch_news.collect(sources, {}, posts, NOW, 8)
    assert len(items) == 1
    return items[0], sources["telegram_channels"]


def test_private_album_selected_after_filtering(tmp_path, monkeypatch, client):
    monkeypatch.setattr(fetch_news, "fetch_public_posts", lambda *a: pytest.fail("private web request"))
    monkeypatch.setattr(fetch_photo, "download", lambda *a: pytest.fail("private web download"))
    story, rows = setup_source(monkeypatch)
    assert story["post_text"] == TEXT and story["views"] == 17
    assert story["source_kind"] == "telegram" and story["url"].startswith("tgpost:")
    assert "1234567890" not in json.dumps(story) and "private:ice" not in json.dumps(story)
    assert len(story["image_urls"]) == 2 and client.downloads == []
    assert not list(tmp_path.rglob("*-p2.json"))
    write_json(tmp_path / "story.json", story)
    write_json(tmp_path / "context.json", {"profile": "hockey"})
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(tmp_path)])
    assert fetch_photo.main() == 0
    meta = read_json(tmp_path / "photo.json")
    assert meta["source_url"] == story["image_urls"][1] and meta["story_url"] == story["url"]
    assert client.downloads == [42, 43] and client.disconnected == 2
    client.entity.noforwards = True
    assert fetch_photo.main() == 1 and read_json(tmp_path / "photo.json")["status"] == "fail"


@pytest.mark.parametrize("change", ["other_album", "media_changed", "edited", "deleted", "channel_changed", "wrong_source"])
def test_changed_private_media_is_rejected(monkeypatch, client, change):
    story, rows = setup_source(monkeypatch)
    if change == "other_album":
        client.posts[0].grouped_id = 56
    elif change == "media_changed":
        client.posts[0].media.photo.id = 22222
    elif change == "edited":
        client.posts[1].message = "Подпись отредактирована"
    elif change == "deleted":
        client.posts.pop()
    elif change == "channel_changed":
        client.entity.id += 1
        with pytest.raises(PermissionError):
            private_news.read_photo(story, rows)
        assert client.downloads == []
        return
    else:
        story["source_id"] = "other"
    assert private_news.read_photo(story, rows) is None
    assert 43 not in client.downloads


@pytest.mark.parametrize("flags", [{"fwd_from": True}, {"noforwards": True}, {"ttl_period": 100}])
def test_skip_restricted_material(flags):
    assert private_news._rows(123, [message(42, **flags)]) == []


def test_private_failure_preserves_public_sources(monkeypatch, client):
    client.entity.noforwards = True
    sources = {"telegram_channels": source_rows(["@sportsru", CHAT])}
    seen = []
    def web(name, *args):
        seen.append(name)
        return [{"message_at": NOW, "text": TEXT}]
    monkeypatch.setattr(fetch_news, "fetch_public_posts", web)
    rows, errors = fetch_news.fetch_channels(sources)
    assert list(rows) == ["tg-sportsru"] and seen == ["sportsru"]
    assert len(errors) == 1 and CHAT not in str(errors)
    monkeypatch.setattr(private_news, "user_ready", lambda: False)
    assert "session_missing" in str(fetch_news.fetch_channels(sources)[1])


def test_no_photo_sharing_between_private_and_public_stories(monkeypatch, client):
    story, _ = setup_source(monkeypatch)
    other = {**story, "url": "https://t.me/tester/21", "image_urls": ["https://site/1.jpg"], "source_id": "tg-tester"}
    for a, b in [(story, other), (other, story)]:
        merged = dedupe_batch([a, b])
        assert len(merged) == 1 and merged[0]["image_urls"] == a["image_urls"]


def test_source_alias_and_membership_only(monkeypatch, client):
    assert private_id(URL) == CHAT == chat_address(URL)
    assert source_rows([URL])[0]["handle"] == CHAT
    with pytest.raises(ValueError):
        source_rows([URL, CHAT])
    invite = "https://t.me/+abcd12345X"
    with pytest.raises(ValueError) as exc:
        source_rows([invite])
    assert "abcd12345X" not in str(exc.value)
    monkeypatch.setenv("TG_SOURCE_ICE", CHAT)
    monkeypatch.delenv("TG_SOURCE_ICE_HOCKEY", raising=False)
    with pytest.raises(ValueError, match="TG_SOURCE_ICE_HOCKEY"):
        source_address("private:ice")
    monkeypatch.setenv("TG_SOURCE_ICE_HOCKEY", invite)
    with pytest.raises(PermissionError):
        private_news._channel(client, "private:ice")
    assert private_news._channel(lambda req: types.ChatInviteAlready(chat=client.entity), "private:ice") == client.entity


def test_private_ad_channel_no_web_fallback(monkeypatch, client):
    for key in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_STRING_SESSION"):
        monkeypatch.setenv(key + "_HOCKEY", "sample")
    monkeypatch.setattr(channels, "inspect_public", lambda *_: pytest.fail("web"))
    client.posts = [message(30, "Сегодня 17:00")]
    rows, origin = channels.load_messages(URL)
    assert origin == "telethon" and rows[0]["message_id"] == 30
    client.posts = []
    assert channels.load_messages(URL) == ([], "telethon")


def test_telegram_access_check_is_read_only(monkeypatch, client):
    monkeypatch.setenv("ADS_CHANNEL_HOCKEY", CHAT)
    monkeypatch.setenv("NEWS_CHANNEL_ID_HOCKEY", "@newsfeed")
    monkeypatch.setattr(client, "get_entity", lambda p: client.entity if p == "@newsfeed" else Obj(id=25, broadcast=True))
    assert telethon_ping.access_check(client) == 0
    client.entity.creator = False
    assert telethon_ping.access_check(client) == 1


def test_distinct_session_and_dry_run(monkeypatch):
    monkeypatch.setenv("TELEGRAM_STRING_SESSION", "common")
    monkeypatch.setenv("TELEGRAM_STRING_SESSION_HOCKEY", "different")
    assert runtime.channel_env("TELEGRAM_STRING_SESSION") == "different"
    monkeypatch.setenv("PUBLISH_ALLOW", "yes")
    monkeypatch.setenv("PUBLISH_ALLOW_HOCKEY", "no")
    assert not runtime.publication_allowed()
    monkeypatch.setenv("PUBLISH_ALLOW", "no")
    monkeypatch.setenv("PUBLISH_ALLOW_HOCKEY", "yes")
    assert not runtime.publication_allowed()


def test_cross_webhook_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("ADS_CHANNEL_HOCKEY", CHAT)
    assert not ingest_ad.accept_payload({"source": "wake", "profile": "epl"})
    assert not ingest_ad.accept_payload({"source": "wake"})
    assert not ingest_ad.accept_payload({"context": "18:00"})
    assert ingest_ad.store_ad({"profile": "hockey", "context": "18:00", "chat_id": -1009876543210}) is None
    assert ingest_ad.store_ad({"profile": "hockey", "source": "manual", "context": "18:00"}) is None
    assert not channels.inbox_path().exists()
    assert ingest_ad.store_ad({"profile": "hockey", "context": "18:00", "chat_id": CHAT})
    assert channels.inbox_path().is_relative_to(tmp_path / "memory/profiles/hockey")
    assert len(channels.read_inbox()) == 1


def test_wrong_event_never_runs_or_binds(tmp_path, monkeypatch):
    monkeypatch.setattr(automation, "ROOT", tmp_path)
    monkeypatch.setattr(automation.subprocess, "call", lambda *a, **kw: pytest.fail("started day"))
    monkeypatch.setattr(sys, "argv", ["automation.py", "--profile", "hockey", "--event", "--bind"])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"source":"wake","profile":"epl"}'))
    assert automation.main() == 2
    assert not (tmp_path / ".tgnews-profile.local").exists()


def test_binding_is_exclusive(tmp_path, monkeypatch):
    monkeypatch.setattr(automation, "ROOT", tmp_path)
    monkeypatch.setattr(runtime, "repo_root", lambda: tmp_path)
    automation.bind_checkout("hockey")
    automation.bind_checkout("hockey")
    with pytest.raises(ValueError):
        automation.bind_checkout("epl")
    monkeypatch.delenv("TGNEWS_PROFILE")
    assert runtime.profile_id() == "hockey"
    runtime.profile_id.cache_clear()
    monkeypatch.setenv("TGNEWS_PROFILE", "football")
    with pytest.raises(ValueError):
        runtime.profile_id()
