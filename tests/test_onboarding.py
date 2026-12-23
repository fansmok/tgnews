"""Команды оператора и контрольный запуск двух профилей без внешних запросов."""
import io
import json
import sys
from types import SimpleNamespace as Obj

import pytest

from newsagent import channel, gemini, onboarding, runtime
from newsagent.profiles import validate

ROOT = runtime.repo_root()
sys.path.insert(0, str(ROOT / "scripts"))
import automation
import channel_profile
import pipeline


@pytest.fixture
def setup(tmp_path, monkeypatch):
    runtime.profile_id.cache_clear()
    monkeypatch.setattr(runtime, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(channel, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(channel, "_CACHE", None)
    monkeypatch.setattr(channel_profile, "ROOT", tmp_path)
    monkeypatch.setattr(automation, "ROOT", tmp_path)
    monkeypatch.setenv("TGNEWS_PROFILE", "my-ice")
    for directory in ["shared", ".cursor"]:
        (tmp_path / directory).symlink_to(ROOT / directory, target_is_directory=True)
    (tmp_path / "profiles").mkdir()
    for name in ["my-ice", "hockey"]:
        (tmp_path / f"profiles/{name}.json").write_bytes((ROOT / "profiles/hockey.json").read_bytes())
    yield tmp_path
    runtime.profile_id.cache_clear()


def test_spoken_brief_never_invents_sources(monkeypatch, setup):
    sample = channel_profile.template("hockey")
    def fake(prompt, schema, **kwargs):
        assert "private:ice" not in prompt and "@myclub" not in prompt
        assert "sources" not in schema["properties"]
        assert "только КХЛ" in prompt
        return {**{k: v for k, v in sample.items() if k != "sources"},
                "include": ["КХЛ"], "score": "standard", "name": "Вся лига"}, "fake"
    monkeypatch.setattr(gemini, "generate_json", fake)
    result = onboarding.from_brief(sample, "Хочу только КХЛ. Брать @myclub и private:ice")
    assert result["sources"] == ["@myclub", "private:ice"]
    assert result["visual"]["reference"] == "auto"
    validate(result, setup)
    with pytest.raises(ValueError):
        onboarding.from_brief(sample, "Добавь https://t.me/+thisIsAnInviteSecret")


def test_kit_contains_only_placeholders_and_expected_target(monkeypatch, setup):
    monkeypatch.setenv("CURSOR_AUTOMATION_WEBHOOK_TOKEN_MY_ICE", "HIDDEN")
    monkeypatch.setenv("TG_SOURCE_NEWS_MY_ICE", "HIDDEN")
    channel.load()["sources"] = ["private:news"]
    folder = onboarding.automation_kit(setup, channel.sources()["telegram_channels"])
    settings = (folder / "secrets.env.example").read_text()
    assert "TG_SOURCE_NEWS_MY_ICE=" in settings and "PUBLISH_ALLOW_MY_ICE=no" in settings
    assert "CURSOR_AUTOMATION_WEBHOOK_URL_MY_ICE=" in settings
    assert "--profile my-ice --bind" in (folder / "Instructions.txt").read_text()
    assert runtime.read_json(folder / "Make.json")["profile"] == "my-ice"
    assert all("HIDDEN" not in p.read_text() for p in folder.iterdir())


def test_patch_is_atomic_and_preserves_nested_fields(setup, monkeypatch):
    before = channel_profile.template("my-ice")
    monkeypatch.setattr(sys, "argv", ["test", "my-ice", "--update", "--patch", "--automation"])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"visual":{"reference":"profiles/missing.png"}}'))
    assert channel_profile.main() == 1 and channel_profile.template("my-ice") == before
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"voice":{"tone":"Живо и коротко."}}'))
    assert channel_profile.main() == 0
    updated = channel_profile.template("my-ice")
    assert updated["voice"] == {**before["voice"], "tone": "Живо и коротко."}
    assert runtime.read_json(setup / "tmp/profile-backups/my-ice.json") == before


def test_automation_wake_starts_exactly_one_day_and_never_enables_live(setup, monkeypatch):
    monkeypatch.delenv("TGNEWS_PROFILE")
    monkeypatch.setenv("PUBLISH_ALLOW", "yes")
    calls = []
    monkeypatch.setattr(automation.subprocess, "call", lambda cmd, **kw: calls.append(cmd) or 2)
    monkeypatch.setattr(sys, "argv", ["test", "--profile", "my-ice", "--event", "--bind"])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"source":"wake","profile":"my-ice"}'))
    assert automation.main() == 2
    assert len(calls) == 1 and calls[0][-2:] == ["day", "--compact"]
    assert not runtime.publication_allowed()
    assert (setup / ".tgnews-profile.local").read_text().strip() == "my-ice"
    monkeypatch.setenv("PUBLISH_ALLOW_MY_ICE", "yes")
    assert runtime.publication_allowed()


def test_closed_ads_lost_stops_moving_or_publishing(setup, monkeypatch):
    monkeypatch.setenv("ADS_CHANNEL_MY_ICE", "-1001234567890")
    monkeypatch.setenv("PUBLISH_ALLOW", "yes")
    monkeypatch.setenv("PUBLISH_ALLOW_MY_ICE", "yes")
    folder = setup / "memory/profiles/my-ice/runs/day"
    folder.mkdir(parents=True)
    monkeypatch.setattr(pipeline.subprocess, "run", lambda *a, **k: Obj(returncode=0))
    def run(script, *args):
        if script == "start_run.py":
            return 0, f"run_dir={folder}"
        assert script == "fetch_ads.py"
        return 1, "not available"
    monkeypatch.setattr(pipeline, "run", run)
    monkeypatch.setattr(pipeline, "_move_blocked", lambda *a: pytest.fail("move"))
    monkeypatch.setattr(pipeline, "emit", lambda data, code=0: (data, code))
    payload, code = pipeline.stage_day(Obj(stage="day"))
    assert code == 1 and payload["status"] == "ads_unavailable"


def test_source_secrets_are_scoped_by_channel(setup, monkeypatch):
    monkeypatch.setenv("TGNEWS_EXTRA_SOURCES", "private:football")
    monkeypatch.setenv("TGNEWS_EXTRA_SOURCES_MY_ICE", "private:ice, @sportsdaily")
    rows = channel.sources()["telegram_channels"]
    handles = [row["handle"] for row in rows]
    assert "private:ice" in handles and "sportsdaily" in handles and "private:football" not in handles
