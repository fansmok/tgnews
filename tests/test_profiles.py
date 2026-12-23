"""Профили каналов, офлайн-отбор и границы между выпусками."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

from newsagent import art, channel, checks, editor, lexicon, outbox, profiles, runtime, schedule, wakes
from newsagent.custom_emoji import pick_custom
from newsagent.runtime import MSK, iso, read_json, write_json
from newsagent.telegram_news import post_to_item
from newsagent.tg_sources import stale_reason

ROOT = runtime.repo_root()
sys.path.insert(0, str(ROOT / "scripts"))
import channel_profile
import copy_workflow
import pipeline
import publish
import webhook_ads
import write_copy
import write_voice

NOW = datetime(2026, 7, 1, 15, 30, tzinfo=MSK)


@pytest.fixture
def select(monkeypatch):
    """Имитируем новый процесс при выборе каждого профиля."""
    def switch(name):
        runtime.profile_id.cache_clear()
        monkeypatch.setenv("TGNEWS_PROFILE", name)
        monkeypatch.setattr(channel, "_CACHE", None)
        return channel.load()

    monkeypatch.setattr(runtime, "_OFFSET", timedelta())
    yield switch
    runtime.profile_id.cache_clear()


@pytest.mark.parametrize("name,good,bad", [
    ("epl", "Ливерпуль возглавил таблицу АПЛ", "Итоги испанской лиги"),
    ("arsenal", "Артета продлил контракт с Арсеналом", "Тульский Арсенал представил тренера"),
    ("hockey", "Обмен в КХЛ с участием Ак Барса", "Арсенал выиграл Кубок Англии"),
    ("basketball", "Рекорд НБА по трехочковым", "НХЛ утвердила перенос матча"),
])
def test_scope_and_priorities(select, name, good, bad):
    cfg = select(name)
    assert lexicon.classify(good, "")["keep"]
    assert lexicon.scope_matches(good, "prioritize")
    assert not lexicon.classify(bad, "")["keep"]
    assert not lexicon.classify(good + " — ставки на спорт", "")["keep"]
    assert not lexicon.classify(good + " — дайджест", "")["keep"]
    assert cfg["topic"] in editor.prompt([], [])
    assert cfg["editorial"] in write_copy.prompt({}, "", "")
    assert not channel.sources()["rss_enabled"]
    assert channel.sources()["feeds"] == []
    assert channel.check_reference("stadium").exists()


def test_source_forms_and_weights():
    rows = profiles.source_rows(["@MyClub", {"handle": "https://t.me/s/SportNews", "weight": 10}, "Example"])
    assert [(r["handle"], r["weight"]) for r in rows] == [("myclub", 5), ("sportnews", 10), ("example", 5)]


@pytest.mark.parametrize("change", [
    {"sources": ["newsname", "https://t.me/s/NewsName"]}, {"sources": ["t.me/tester/11"]},
    {"sources": []}, {"sources": [{"handle": "testtt", "weight": True}]},
    {"voice": {"mode": "unknown"}}, {"voice": {"gap": -1}}, {"crests": True},
    {"icon": "ВПЕРЁД"}, {"include": []}, {"include": ["*"]}, {"include": ["т*ест"]},
    {"hours": [10, 9, 12]}, {"windows": ["08:00", "08:10-10:00"]}, {"score": "large"},
    {"visual": {"footer": "TEST", "reference": "profiles/../test.jpg"}},
    {"visual": {"footer": "TEST", "reference": "https://t.me/file.png"}},
    {"visual": {"footer": "TEST", "accent": "#FFZ123"}}, {"unknown": 1},
])
def test_reject_bad_profile(change):
    with pytest.raises(ValueError):
        profiles.validate({**channel_profile.template("hockey"), **change}, ROOT)


def test_dynamic_hours_and_exact_slots(monkeypatch, select):
    cfg = select("hockey")
    cfg["hours"] = [3, 8, 16]
    assert channel.sources()["expand_age_hours"] == 8
    grid = profiles.grid_from(["09:00", "12:45-12:45", "18:00-19:00"])
    monkeypatch.setattr(schedule, "OPENING_AT", datetime.strptime("09:00", "%H:%M").time())
    monkeypatch.setattr(schedule, "POST_BANDS", grid["bands"])
    day = date(2026, 7, 5)
    slots = schedule.day_slots(day, [])
    assert len(slots) == grid["daily_posts"] == 3
    assert [s.strftime("%H:%M") for s, _ in slots[:2]] == ["09:00", "12:45"]
    ads = [{"time": iso(slots[1][0]), "kind": "ad"}]
    moved = schedule.day_slots(day, ads)
    assert len([s for s, reason in moved if reason == "regular"]) == 3
    assert not any(schedule.in_blackout(s, ads) for s, _ in moved)


def test_tg_item_fresh_at_publication_and_score(select):
    cfg = select("basketball")
    source = channel.sources()["telegram_channels"][0]
    title = "Лейкерс победили в матче регулярного чемпионата НБА со счётом 112:108"
    post = {"text": title, "message_at": NOW, "url": "https://t.me/sportsru/35", "photos": ["photo"]}
    item = post_to_item(post, source, NOW, 8, lexicon.load_lexicon(), NOW + timedelta(minutes=30))
    assert item and item["action"] == "result" and item["source_kind"] == "telegram"
    assert post_to_item(post, source, NOW, 8, lexicon.load_lexicon(), NOW + timedelta(minutes=31)) is None
    assert lexicon.match_scores("Начало игры в 19:30, сбор с 09:00") == []
    assert art.card_facts(item, {})["score"] == "112 : 108"
    assert stale_reason("Победный трёхочковый защитника НБА", 0.6)
    cfg["score"] = "none"
    assert not lexicon.match_scores(title)
    select("hockey")
    assert stale_reason("Овечкин забросил шайбу в НХЛ", 0.6)
    assert not stale_reason("Овечкин забросил шайбу в НХЛ", 0.5)
    assert not lexicon.scope_matches("МКХЛ", "include")


def test_author_voice_script_and_fallback(tmp_path, select):
    cfg = select("hockey")
    write_json(tmp_path / "story.json", {"title": "Овечкин забросил шайбу в НХЛ"})
    assert set(copy_workflow.prepare_fallback(tmp_path)) == {"voice.json", "copy.json"}
    brief = (tmp_path / "copy-brief.md").read_text()
    assert cfg["voice"]["tone"] in brief and cfg["editorial"] in brief and "160" in brief
    assert "160" in write_voice.prompt({}, "")
    assert write_voice.normalize({"comment": "Это серьёзное усиление."}, "test")["reason"] == "author"
    assert not write_voice.normalize({"comment": "Мнение редакции — всё отлично!"}, "test")["comment"]
    assert not write_voice.normalize({"comment": "А" * 161}, "test")["comment"]


def test_no_paid_voice_request_and_no_cursor_voice(tmp_path, select, monkeypatch):
    select("basketball")
    monkeypatch.setattr(write_voice, "generate_json", lambda *a, **k: pytest.fail("unexpected paid request"))
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(tmp_path)])
    assert write_voice.main() == 0
    assert read_json(tmp_path / "voice.json")["reason"] == "voice_disabled"
    write_json(tmp_path / "story.json", {"title": "НБА представила расписание", "source_kind": "telegram"})
    assert copy_workflow.prepare_fallback(tmp_path) == ["copy.json"]


def test_voice_gap_counts_approved_posts(tmp_path, select):
    cfg = select("epl")
    assert cfg["voice"]["tone"] in write_voice.voice_rules("STATUS: ready")
    for index, comment in enumerate(["Удачи!", None, None]):
        d = tmp_path / f"R-20260701-{index+1}000"
        write_json(d / "machine.json", {"status": "PASS"})
        write_json(d / "voice.json", {"comment": comment})
    assert write_voice.voice_context(tmp_path / "R-20260701-3000", "STATUS: ready")[0]
    assert not write_voice.voice_context(tmp_path / "R-20260701-4000", "STATUS: ready")[0]
    cfg["voice"]["gap"] = 0
    assert not write_voice.voice_context(tmp_path / "R-20260701-2000", "STATUS: ready")[0]


def test_two_models_use_profile_colours_and_subject(select):
    cfg = select("hockey")
    for model in ({"id": "gpt-image"}, {"id": "nano-banana"}):
        for board in (True, False):
            prompt = (art.infographic_prompt({"facts": ["Север | 2"]}, "Таблица", model=model)
                      if board else art.build_prompt({}, {"title": "Новый капитан"}, "main", {}, model=model))
            assert cfg["visual"]["footer"] in prompt and "GOL88.RU" not in prompt
            assert cfg["topic"] in prompt and cfg["visual"]["accent"] in prompt
            assert "футбол" not in prompt.lower()
    assert channel.resolve_reference("tactics")[0] == "tactics"
    cfg["visual"]["reference"] = "assets/brand/reference/channel-style.jpg"
    cfg["visual"]["references"] = {}
    assert channel.resolve_reference("tactics")[0] == "stadium"
    select("arsenal")
    assert channel.resolve_reference("tactics")[0] == "tactics"


def test_profile_cannot_see_football_memory_or_wakes(select, monkeypatch):
    for name in ("NEWS_CHANNEL_ID", "ADS_CHANNEL", "CURSOR_AUTOMATION_WEBHOOK_URL", "WEBHOOK_SECRET"):
        monkeypatch.setenv(name, "base")
        monkeypatch.delenv(name + "_HOCKEY", raising=False)
    select("hockey")
    for name in ("NEWS_CHANNEL_ID", "ADS_CHANNEL", "CURSOR_AUTOMATION_WEBHOOK_URL", "WEBHOOK_SECRET"):
        assert not runtime.channel_env(name)
    monkeypatch.setenv("NEWS_CHANNEL_ID_HOCKEY", "ice")
    assert runtime.channel_env("NEWS_CHANNEL_ID") == "ice"
    assert outbox.path() == ROOT / "memory/profiles/hockey/outbox.json"
    assert not wakes._body_stamp(json.dumps({"prepare_at": iso(NOW)}))
    assert wakes._body_stamp(json.dumps({"prepare_at": iso(NOW), "profile": "hockey"}))
    select("football")
    assert runtime.channel_env("NEWS_CHANNEL_ID") == "base"
    assert outbox.path() == ROOT / "memory/outbox.json"
    assert not channel.direction() and channel.football()


def test_fail_closed_cross_channel(tmp_path, select):
    select("hockey")
    for name in (None, "epl"):
        if name:
            write_json(tmp_path / "context.json", {"profile": name})
        assert pipeline.produce_run(str(tmp_path))[0]["status"] == "refused"
        assert pipeline.publish_run(str(tmp_path))[0]["status"] == "refused"
        assert publish.publish(tmp_path) == 1
        assert not (tmp_path / "publish-result.json").exists()


def test_machine_check_author_hockey_change_and_wrong_icon(tmp_path, select):
    cfg = select("hockey")
    title = "Клуб КХЛ продлил контракт с тренером до 2028 года"
    metadata = {"status": "ok", "width": 600, "height": 600}
    story = {"title": title, "url": "https://t.me/championat/100", "source_kind": "telegram",
             "published_at": iso(NOW), "action": "contract"}
    for name, data in {
        "context": {"profile": "hockey"}, "story": story, "copy": {"title": title, "paragraphs": []},
        "emoji": pick_custom(story, {}, "main", {}), "memory-decision": {"duplicate": False},
        "design": {**metadata, "file": "card.jpg", "engine": "test"},
        "photo": {**metadata, "file": "card.jpg"}, "photo-review": {"verdict": "PASS"},
        "slot-plan": {"publish_at": iso(NOW + timedelta(minutes=10)), "reason": "regular", "batch_defer": True},
        "voice": {"comment": "Для клуба важна стабильность.", "reason": "author"},
    }.items():
        write_json(tmp_path / f"{name}.json", data)
    Image.new("RGB", (600, 600), "navy").save(tmp_path / "card.jpg")
    result = checks.machine_check(tmp_path)
    assert result["status"] == "PASS", {k: v for k, v in result["checks"].items() if v["status"] == "FAIL"}
    caption = result["caption"]
    assert "🏒" in caption["html"] and "<b>Мнение редакции — </b>" in caption["html"]
    write_json(tmp_path / "caption.json", caption)
    before = checks.review_fingerprint(tmp_path)
    cfg["visual"]["accent"] = "#FFEEDD"
    assert checks.review_fingerprint(tmp_path) != before
    write_json(tmp_path / "emoji.json", {"title_emoji": {"set_name": "unicode_fallback", "fallback": "⚽"}})
    assert checks.machine_check(tmp_path)["checks"]["emoji"]["status"] == "FAIL"
    cfg["voice"]["mode"] = "off"
    assert checks.machine_check(tmp_path)["checks"]["comment"]["status"] == "FAIL"


def test_embedded_templates():
    html = (ROOT / "channel-studio.html").read_text()
    data = json.loads(html.split('<script type="application/json" id="presets">')[1].split("</script>")[0])
    for name in ("football", "arsenal", "epl", "basketball", "hockey"):
        assert data[name] == channel_profile.template(name)
        profiles.validate(data[name], ROOT)



def test_clone_exclusive_with_hyphenated_name(tmp_path, monkeypatch, select):
    select("football")
    (tmp_path / "profiles").mkdir()
    (tmp_path / "shared").symlink_to(ROOT / "shared", target_is_directory=True)
    (tmp_path / "assets").mkdir()
    data = channel_profile.template("hockey")
    write_json(tmp_path / "profiles/hockey.json", data)
    monkeypatch.setattr(channel_profile, "ROOT", tmp_path)
    monkeypatch.setattr(channel, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(channel, "_CACHE", None)
    monkeypatch.setattr(sys, "argv", ["test", "my-ice", "--clone", "hockey"])
    runtime.profile_id.cache_clear()
    assert channel_profile.main() == 0
    assert runtime.env_key("NEWS_CHANNEL_ID") == "NEWS_CHANNEL_ID_MY_ICE"
    assert channel_profile.main() == 1
    assert read_json(tmp_path / "profiles/my-ice.json") == data


def test_cli_validates_in_real_process():
    result = subprocess.run([sys.executable, str(ROOT / "scripts/channel_profile.py"), "basketball",
                             "--text", "Лейкерс обновили рекорд НБА"], capture_output=True, text=True)
    assert result.returncode == 0 and "пропустил" in result.stdout and "NEWS_CHANNEL_ID_BASKETBALL" in result.stdout


def test_cache_reuses_rankings_when_changing_design(select, monkeypatch):
    cfg = select("hockey")
    calls = []

    def rank(items, recent):
        calls.append(items)
        return {"engine": "sample", "ratings": {0: {"skip": False, "importance": 8}}}

    monkeypatch.setattr(editor, "rank", rank)
    item = {"title": "КХЛ объявила дату матча", "url": "https://t.me/example/22"}
    assert editor.cached_ratings([item], [])[1] == "sample"
    cfg["visual"]["footer"] = "ICE"
    assert editor.cached_ratings([item], [])[1] == "cache"
    cfg["topic"] = "Только финалы КХЛ"
    assert editor.cached_ratings([item], [])[1] == "sample"
    assert len(calls) == 2


def test_automatic_reference_cache_and_new_palette(select):
    cfg = select("hockey")
    path = channel.check_reference("feature")
    modified = path.stat().st_mtime_ns
    assert path == channel.check_reference("feature") and path.stat().st_mtime_ns == modified
    assert path != channel.check_reference("pace")
    cfg["visual"]["accent"] = "#FFFFFF"
    assert channel.check_reference("feature") != path


def test_custom_reference_does_not_inherit_football_variants(select):
    base = select("football")
    data = channel_profile.template("arsenal")
    data["visual"].pop("references")
    data["visual"]["reference"] = "profiles/images/custom.jpg"
    assert profiles.apply(base, data, "club", ROOT)["visual"]["references"] == {}


def test_webhook_secret_cannot_be_inherited(select, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "original")
    monkeypatch.delenv("WEBHOOK_SECRET_EPL", raising=False)
    select("epl")
    key = "X-Telegram-Bot-Api-Secret-Token"
    assert not webhook_ads.authorized({key: "original"})
    assert not webhook_ads.authorized({})
    monkeypatch.setenv("WEBHOOK_SECRET_EPL", "league")
    assert webhook_ads.authorized({key: "league"})
    assert not webhook_ads.authorized({key: "original"})


def test_reserved_paths_and_missing_profiles(select):
    with pytest.raises(ValueError):
        select("../football")
    with pytest.raises(ValueError, match="Нет профиля"):
        select("missing-channel-that-does-not-exist")
