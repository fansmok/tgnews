"""Проверки экономии без обращения к платным API и Telegram."""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from newsagent import editor, gemini, runtime
from newsagent.channel import file, prompt_rules
from newsagent.runtime import MSK, iso, read_json, write_json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import open_post
import pipeline
import write_copy
import write_voice
from copy_workflow import prepare_fallback, start_revision

NOW = datetime(2026, 12, 21, 17, tzinfo=MSK)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "_OFFSET", timedelta())
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("unexpected API request"))
    monkeypatch.setattr(pipeline, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(pipeline, "now_msk", lambda: NOW)
    monkeypatch.setattr(pipeline, "DAY_PLAN", tmp_path / "memory" / "day-plan.json")
    monkeypatch.setattr(pipeline, "HANDOFF", tmp_path / "unused")


@pytest.fixture
def folder(tmp_path):
    run = tmp_path / "R-20261221-1700-reg"
    write_json(run / "story.json", {"source_kind": "telegram", "title": "У «Милана» новый тренер",
                                    "summary": "Контракт рассчитан до 2028 года.", "url": "https://t.me/demo/1"})
    return run


def test_small_prompts_keep_rules_and_data_once(folder):
    story = read_json(folder / "story.json")
    source = story["title"] + "\n" + story["summary"]
    request = write_copy.prompt(story, source, file("editorial").read_text())
    assert len(request) < 2800
    assert request.count(story["title"]) == request.count(story["summary"]) == 1
    assert "слова первой стороны" in request and "лёгкий рерайт" in request
    voice = write_voice.prompt({"title": story["title"]}, file("voice").read_text())
    assert len(voice) < 1900 and "200 символов" in voice
    assert prompt_rules("Стиль другого канала") == "Стиль другого канала"
    assert prompt_rules("Полный текст <!-- prompt -->") == "Полный текст <!-- prompt -->"
    assert write_copy.source_for_copy("Текст", "Текст", "") == ("Текст", False)


def test_only_missing_voice_is_delegated_and_after_copy_never_calls_gemini(folder, monkeypatch):
    copy = {"title": "«Милан» сменил тренера", "engine": "gemini", "source_text": "Длинный исходник"}
    write_json(folder / "copy.json", copy)
    write_json(folder / "photo-review.json", {"verdict": "PASS"})
    assert prepare_fallback(folder) == ["voice.json"]
    text = (folder / "copy-brief.md").read_text()
    assert text.startswith("Запиши только voice.json\n")
    assert copy["title"] in text and "Длинный исходник" not in text
    write_json(folder / "voice.json", {"comment": None, "reason": "not_needed", "engine": "cursor"})
    called = []
    monkeypatch.setattr(pipeline, "run", lambda script, *args: called.append(script) or (0, ""))
    monkeypatch.setattr(pipeline, "summary", lambda *a: {"machine": "PASS"})
    assert pipeline.stage_after_copy(SimpleNamespace(run_dir=str(folder))) == 0
    assert called == ["place_emoji.py"]
    assert read_json(folder / "copy.json") == copy and not (folder / "copy-brief.md").exists()


def test_fallback_uses_source_from_disk_and_respects_rhythm(folder, monkeypatch):
    monkeypatch.setattr(write_voice, "voice_config", lambda: {"gap": 1})
    other = folder.parent / "R-20261221-1400-reg"
    write_json(other / "machine.json", {"status": "PASS"})
    write_json(other / "voice.json", {"comment": "⚡ — да\n🤔 — нет"})
    assert prepare_fallback(folder) == ["copy.json"]
    write_json(folder / "copy.json", {"title": "«Милан» сменил тренера", "source_text": "другое", "engine": "cursor"})
    write_json(folder / "voice.json", {"comment": "⚡ — да", "engine": "cursor"})
    assert not prepare_fallback(folder)
    assert read_json(folder / "copy.json")["source_text"].endswith("2028 года.")
    assert read_json(folder / "voice.json")["comment"] is None


def test_reactions_vary_after_a_silent_post(folder):
    for hour, comment in [("1000", "🔥 — да\n🤨 — нет"), ("1400", None)]:
        other = folder.parent / f"R-20261221-{hour}-reg"
        write_json(other / "machine.json", {"status": "PASS"})
        write_json(other / "voice.json", {"comment": comment})
    assert write_voice.voice_context(folder, "STATUS: ready") == ("", ["🔥", "🤨"])
    assert write_voice.voice_context(folder, "") == ("voice_not_configured", [])


def test_voice_only_revision_one_model_call_and_retries_reuse_files(folder, monkeypatch):
    copy = {"title": "«Милан» сменил тренера", "paragraphs": []}
    write_json(folder / "copy.json", copy)
    write_json(folder / "voice.json", {"comment": "🤣 — да"})
    write_json(folder / "critic.json", {"verdict": "REWORK", "target": "fn-copy", "voice_only": True, "issues": ["смех"]})
    requests = []
    monkeypatch.setattr(write_voice, "generate_json", lambda prompt, *a, **k: requests.append(prompt) or
                        ({"comment": "👍 — да\n🤔 — нет", "reason": "poll"}, "test"))
    monkeypatch.setattr(write_copy, "generate_json", lambda *a, **k: pytest.fail("rewrote copy"))
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(folder)])
    monkeypatch.setattr(pipeline, "summary", lambda *a: {"machine": "PASS"})

    def run(name, *args):
        if name == "place_emoji.py":
            return 0, ""
        assert name == "write_voice.py"
        assert not (folder / "voice.json").exists()
        return write_voice.main(), ""

    monkeypatch.setattr(pipeline, "run", run)
    args = SimpleNamespace(run_dir=str(folder), target="fn-copy")
    assert pipeline.stage_rework(args) == 0
    assert read_json(folder / "copy.json") == copy
    assert pipeline.stage_rework(args) == 1  # повтор команды без нового вердикта
    assert write_copy.main() == write_voice.main() == 0
    assert len(requests) == 1 and "Исправь реплику: смех" in requests[0]


def test_rework_fallback_revokes_stale_text_and_voice(folder):
    for name in ("copy", "voice", "machine", "critic"):
        write_json(folder / f"{name}.json", {"title": "Старая версия", "comment": "Старая реплика"})
    start_revision(folder, ["Вернуть срок"], voice_only=False)
    assert prepare_fallback(folder) == ["copy.json", "voice.json"]
    assert "Вернуть срок" in (folder / "copy-brief.md").read_text()
    assert not (folder / "critic.json").exists() and not (folder / "machine.json").exists()


def test_gemini_design_problems_are_expected_noise():
    problem = "inspect_photo.py: PHOTO_FAILED не удалось прочитать инфографику (GeminiUnavailable)"
    assert pipeline._gemini_down_problems([problem])
    assert not pipeline._gemini_down_problems(["compose_photo.py: DESIGN_FAILED rows"])


def test_cursor_source_board_miss_is_expected_when_vision_down(folder):
    write_json(
        folder / "photo-kind.json",
        {"engine": "heuristic", "needs_source_board": True, "gemini_vision_down": True},
    )
    missing = ["source-board.json"]
    assert pipeline._cursor_miss_gemini_down(folder, missing)
    assert pipeline._cursor_miss_gemini_down(
        folder, ["source-board.json", "copy.json", "voice.json"]
    )
    assert not pipeline._cursor_miss_gemini_down(folder, ["copy.json"])


def test_cursor_miss_with_gemini_copy_path_is_expected(folder):
    write_json(folder / "photo-kind.json", {"kind": "photo", "subtype": "other", "news_in_image": False})
    write_json(folder / "fallback-attempts.json", {"missing": ["copy.json", "voice.json"]})
    assert pipeline._cursor_miss_gemini_down(folder, ["copy.json", "voice.json"])
    write_json(
        folder / "copy.json",
        {"title": "t", "paragraphs": [], "bold_spans": [], "quote": None, "engine": "cursor", "_stub": True},
    )
    assert pipeline._cursor_miss_gemini_down(folder, ["copy.json"])


def test_cursor_copy_gate_records_attempt_before_second_cursor(folder):
    write_json(folder / "photo-kind.json", {"kind": "photo", "subtype": "other", "news_in_image": False})
    assert pipeline._cursor_copy_pending(folder) == ("needs_llm_copy", ["copy.json", "voice.json"])
    assert (folder / "fallback-attempts.json").is_file()
    status, missing = pipeline._cursor_copy_pending(folder)
    assert status == "recovered" and "copy.json" in missing
    assert read_json(folder / "copy.json")["engine"] == "story_fallback"
    assert not (folder / "copy-brief.md").exists()


def test_cursor_copy_partial_fill_gets_second_brief_for_voice(folder):
    write_json(folder / "photo-kind.json", {"kind": "photo", "subtype": "other", "news_in_image": False})
    assert pipeline._cursor_copy_pending(folder) == ("needs_llm_copy", ["copy.json", "voice.json"])
    write_json(
        folder / "copy.json",
        {"title": "У «Милана» новый тренер", "paragraphs": ["до 2028"], "bold_spans": [], "quote": None, "engine": "cursor"},
    )
    assert pipeline._cursor_copy_pending(folder) == ("needs_llm_copy", ["voice.json"])
    text = (folder / "copy-brief.md").read_text()
    assert text.startswith("Запиши только voice.json\n")
    status, missing = pipeline._cursor_copy_pending(folder)
    assert status == "recovered" and missing == ["voice.json"]
    assert read_json(folder / "copy.json")["engine"] == "cursor"


def test_malformed_fallback_has_a_stop_condition(folder, monkeypatch):
    (folder / "copy.json").write_text('{"title":')
    write_json(folder / "voice.json", {"comment": []})
    monkeypatch.setattr(pipeline, "report", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "summary", lambda *a, **k: {"machine": "PASS"})
    monkeypatch.setattr(pipeline, "run", lambda script, *args: (0, ""))
    args = SimpleNamespace(run_dir=str(folder))
    assert pipeline.stage_after_copy(args) == 3
    assert pipeline.stage_after_copy(args) == 0
    assert read_json(folder / "copy.json")["engine"] == "story_fallback"
    assert not (folder / "copy-brief.md").exists()


def test_prepare_fallback_seeds_stubs_and_run_dir_path(folder):
    assert set(prepare_fallback(folder)) == {"copy.json", "voice.json"}
    stub = read_json(folder / "copy.json")
    assert stub["engine"] == "cursor" and stub["title"] == "У «Милана» новый тренер"
    assert stub.get("_stub") is True
    brief = (folder / "copy-brief.md").read_text()
    assert str(folder.resolve()) in brief and "_stub" in brief


def test_stub_copy_is_not_valid_until_cursor_finishes(folder):
    write_json(
        folder / "copy.json",
        {"title": "У «Милана» новый тренер", "paragraphs": [], "bold_spans": [], "quote": None,
         "engine": "cursor", "_stub": True},
    )
    assert prepare_fallback(folder) == ["copy.json", "voice.json"]
    write_json(
        folder / "copy.json",
        {"title": "У «Милана» новый тренер", "paragraphs": [], "bold_spans": [], "quote": None, "engine": "cursor"},
    )
    write_json(folder / "voice.json", {"comment": None, "reason": "not_needed", "engine": "cursor"})
    assert not prepare_fallback(folder)


@pytest.mark.parametrize("replacement,limit", [(False, 2), (True, 1)])
def test_critic_rework_limit_on_disk(folder, monkeypatch, replacement, limit):
    if replacement:
        write_json(folder / "replaced.json", {"attempt": 1})
    args = SimpleNamespace(run_dir=str(folder), target="fn-design")
    for attempt in range(limit + 1):
        write_json(folder / "critic.json", {"verdict": "REWORK", "target": args.target, "issues": ["свет"]})
        assert pipeline.stage_rework(args) == (0 if attempt < limit else 2)


def test_irrelevant_machine_error_and_unchanged_response_do_not_burn_retries(folder, monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "copy_chain", lambda *a: calls.append(1) or {"problems": []})
    monkeypatch.setattr(pipeline, "report", lambda *a, **k: None)
    for check, expected in [("emoji_club_needed", 0), ("design", 0), ("paragraphs", 1)]:
        fail = {"machine": "FAIL", "failed_checks": {check: "bad"}}
        write_json(folder / "machine.json", {"status": "FAIL", "checks": {check: {"status": "FAIL", "detail": "bad"}}})
        monkeypatch.setattr(pipeline, "summary", lambda *a: fail)
        assert pipeline._auto_rework(str(folder), fail, 1)[1] == 1
        assert len(calls) == expected


def test_editor_deduplicates_but_rechecks_edited_telegram_posts(monkeypatch):
    calls = []
    monkeypatch.setattr(editor, "rank", lambda items, titles: calls.append(len(items)) or
                        {"engine": "test", "ratings": {0: {"importance": 9, "skip": False}}})
    row = {"url": "https://t.me/test/1", "title": "Интерес к форварду"}
    editor.cache_path().write_text("{")
    editor.cached_ratings([row, row], [])
    editor.cached_ratings([{**row, "age_hours": 6}], [])
    editor.cached_ratings([{**row, "title": "Форвард подписал контракт"}], [])
    assert calls == [1, 1]


def test_429_and_404_are_not_repeated_and_usage_has_no_prompt(monkeypatch, folder):
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.setenv("TGNEWS_USAGE_DIR", str(folder))
    monkeypatch.setenv("TGNEWS_USAGE_ROLE", "write_voice")
    monkeypatch.setattr(gemini, "model_order", lambda: ["missing", "busy", "gemini-2.5-flash"])
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if "missing:" in url:
            return httpx.Response(404)
        if "busy:" in url:
            return httpx.Response(429, headers={"Retry-After": "30"})
        config = kwargs["json"]["generationConfig"]
        assert config["maxOutputTokens"] == 384 and config["thinkingConfig"]["thinkingBudget"] == 0
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}],
                                         "usageMetadata": {"promptTokenCount": 17, "totalTokenCount": 24, "raw": "private"}})

    monkeypatch.setattr(httpx, "post", post)
    for _ in range(2):
        gemini.generate_json("private", {"type": "OBJECT"}, temperature=0, max_output=384)
    assert len(calls) == 4
    stats = read_json(folder / "ai-usage.json")
    assert stats == {"write_voice": {"requests": 4, "unmetered": 2, "promptTokenCount": 34, "totalTokenCount": 48}}


def test_compact_director_does_not_drop_alerts():
    data = {"timetable": [{"reason": "regular"}, {"reason": "ad_overwrite"}], "slots": [{"reason": "regular"}],
            "scheduler": "failed", "move_alerts": [{"detail": "ПОСТ ВЫЙДЕТ В ПАУЗУ"}], "wakes": ["x"]}
    result = pipeline.compact(data)
    assert "timetable" not in result and result["pending_overwrites"] == 1
    for key in ("slots", "scheduler", "move_alerts", "wakes"):
        assert result[key] == data[key]


def test_midnight_and_batch_isolation(folder, monkeypatch):
    monkeypatch.setattr(pipeline, "ROOT", folder.parent)
    first, second = pipeline._batch_path("abcdef123456"), pipeline._batch_path("0123456789ab")
    with pytest.raises(ValueError):
        pipeline._batch_path("../../bad")
    before = NOW.replace(hour=23, minute=50)
    write_json(first, {"date": before.date().isoformat(), "created_at": iso(before), "prepared": [str(folder)]})
    write_json(second, {"date": before.date().isoformat(), "prepared": []})
    monkeypatch.setattr(pipeline, "DAY_PLAN", first)
    monkeypatch.setattr(pipeline, "now_msk", lambda: before + timedelta(minutes=20))
    assert pipeline._read_plan()["prepared"] == [str(folder)]
    monkeypatch.setattr(pipeline, "now_msk", lambda: before + timedelta(days=1))
    assert pipeline._read_plan() == {}


def test_replacement_retains_diagnostics_without_reusing_content(tmp_path, monkeypatch):
    folder = tmp_path / "memory/runs/R-20261221-1700-reg"
    write_json(folder / "critic.json", {"verdict": "REJECT"})
    write_json(folder / "difficulties/fn-copy.json", {"status": "difficulty"})
    write_json(folder / "ai-usage.json", {"requests": 5})
    monkeypatch.setattr(open_post, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["open_post", "--publish-at", iso(NOW), "--fresh"])
    assert open_post.main() == 0
    assert (folder / "difficulties/fn-copy.json").exists()
    assert read_json(folder / "ai-usage.json")["requests"] == 5
    assert not (folder / "critic.json").exists()


def test_resuming_batch_returns_pending_roles_without_reprocessing(folder, monkeypatch, capsys):
    import json
    write_json(folder / "machine.json", {"status": "PASS"})
    (folder / "critic-brief.md").write_text("ready")
    other = folder.parent / "R-20261221-1900-reg"
    other.mkdir()
    (other / "copy-brief.md").write_text("needs voice")
    write_json(pipeline.DAY_PLAN, {"created_at": iso(NOW), "date": NOW.date().isoformat(),
                                   "prepared": [str(folder), str(other)]})
    monkeypatch.setattr(pipeline, "_prepare_one", lambda *a: pytest.fail("unnecessary work"))
    assert pipeline.stage_prepare(SimpleNamespace(skip_regular=False, workers=2)) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ready"] == [str(folder)] and data["needs_copy"] == [str(other)]


def test_empty_statement_rejected_before_paid_design_and_voice(folder, monkeypatch):
    write_json(folder / "copy.json", {"title": "«Динамо» выступило с заявлением по судейству", "paragraphs": []})
    monkeypatch.setattr(pipeline, "_prepare_photo", lambda *a: {"problems": []})
    monkeypatch.setattr(pipeline, "_write_copy", lambda *a: {"problems": []})
    monkeypatch.setattr(pipeline, "remember_story", lambda *a: None)
    monkeypatch.setattr(pipeline, "_finish_copy", lambda *a: pytest.fail("unnecessary voice"))
    monkeypatch.setattr(pipeline, "design_chain", lambda *a: pytest.fail("unnecessary Kie request"))
    payload, code = pipeline.produce_run(str(folder))
    assert code == 2 and payload["reason"] == "statement_without_content"


def test_usage_summary_counts_requests_with_missing_and_damaged_reports(folder):
    from newsagent.usage import summarize

    write_json(folder / "ai-usage.json", {"pick_story": {"requests": 2, "unmetered": 1, "totalTokenCount": 40}})
    write_json(folder.parent / "R-2/ai-usage.json", {"pick_story": {"requests": 1, "totalTokenCount": 20}})
    write_json(folder.parent / "R-3/ai-usage.json", [])
    result = summarize(folder.parent)
    assert result["totalTokenCount"] == 60 and result["requests"] == 3 and result["unmetered"] == 1
    assert result["unreadable"] == 1 and result["by_stage"]["pick_story"]["requests"] == 3


def test_director_keeps_batch_when_another_webhook_arrives(tmp_path, monkeypatch, capsys):
    import json
    from types import SimpleNamespace

    monkeypatch.setattr(pipeline, "ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "COMPACT", True)
    monkeypatch.setattr(pipeline, "load_dotenv", lambda: None)
    monkeypatch.setattr(pipeline.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(pipeline, "adopt_channel", lambda: {"status": "ok"})
    monkeypatch.setattr(pipeline, "_move_blocked", lambda *a: [])
    monkeypatch.setattr(pipeline, "arm_wakes", lambda *a: {"scheduler": "none"})
    monkeypatch.setattr(pipeline, "slots_due", lambda now, pending, ads: pending)
    monkeypatch.setattr(pipeline, "next_prepare_at", lambda *a: None)
    monkeypatch.setattr(pipeline, "prepare_wakes", lambda *a: [])
    slot = {"publish_at": NOW + timedelta(minutes=25), "reason": "regular"}
    monkeypatch.setattr(pipeline, "batch_slots", lambda *a: [slot])

    def run(script, *args):
        if script == "start_run.py":
            return 0, f"run_dir=memory/runs/{args[-1]}"
        assert script == "fetch_ads.py"
        write_json(tmp_path / args[-1] / "ads.json", {"status": "ok", "items": []})
        return 0, ""

    monkeypatch.setattr(pipeline, "run", run)
    monkeypatch.setattr(sys, "argv", ["pipeline", "day", "--compact"])
    assert pipeline.main() == 0
    batch = json.loads(capsys.readouterr().out)
    first_id = batch["batch_id"]
    assert "timetable" not in batch and batch["slots"][0]["reason"] == "regular"
    slot = {"publish_at": NOW + timedelta(minutes=40), "reason": "ad_overwrite"}
    assert pipeline.main() == 0
    other_id = json.loads(capsys.readouterr().out)["batch_id"]
    assert first_id != other_id and read_json(pipeline._batch_path(other_id))["slots"][0]["reason"] == "ad_overwrite"
    seen = []
    monkeypatch.setattr(pipeline, "_prepare_one", lambda row: seen.append(row["reason"]) or {**row, "status": "no_news"})
    monkeypatch.setattr(sys, "argv", ["pipeline", "prepare", "--compact", "--batch-id", first_id])
    assert pipeline.main() == 2 and seen == ["regular"]


@pytest.mark.parametrize("scheduled", [False, True], ids=["feed", "scheduled"])
@pytest.mark.parametrize("fallback", [False, True], ids=["produce", "after_copy"])
def test_fresh_machine_skips_repeat_before_kie(folder, tmp_path, monkeypatch, scheduled, fallback):
    """Новая VM ещё не знает задачу Kie. У другой минуты уже есть эта новость в Telegram."""
    from newsagent import ads_watch, telegram_user

    write_json(folder / "slot-plan.json", {"publish_at": iso(NOW + timedelta(minutes=30))})
    write_json(folder / "copy.json", {"title": "Гарри Кейн сообщил, что новый контракт с «Баварией» чрезвычайно близок",
                                      "paragraphs": []})
    reads = []

    def posts(chat, hours):
        reads.append(chat)
        return [{"id": 20, "scheduled": scheduled, "date": NOW + timedelta(minutes=15 if scheduled else -10),
                 "text": "Новый контракт Кейна с «Баварией» крайне близок и будет оформлен в ближайшие дни"}]

    monkeypatch.setattr(ads_watch, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(ads_watch, "now_msk", lambda: NOW)
    monkeypatch.setattr(ads_watch, "user_ready", lambda: True)
    monkeypatch.setattr(ads_watch, "channel_env", lambda key: "@demo")
    monkeypatch.setattr(telegram_user, "channel_posts", posts)
    monkeypatch.setattr(pipeline, "_prepare_photo", lambda *a: {"problems": []})
    monkeypatch.setattr(pipeline, "_write_copy", lambda *a: {"problems": []})
    monkeypatch.setattr(pipeline, "_finish_copy", lambda *a: pytest.fail("unnecessary voice"))
    monkeypatch.setattr(pipeline, "design_chain", lambda *a: pytest.fail("duplicate Kie task"))
    monkeypatch.setattr(pipeline, "run", lambda *a: pytest.fail("unexpected script"))
    if fallback:
        monkeypatch.setattr(pipeline, "prepare_fallback", lambda *_: [])
        monkeypatch.setattr(pipeline, "report", lambda *a, **kw: None)
        assert pipeline.stage_after_copy(SimpleNamespace(run_dir=str(folder))) == 2
    else:
        payload, code = pipeline.produce_run(str(folder))
        assert code == 2 and payload["reason"] == "channel_duplicate"
    assert reads == ["@demo"]
    assert read_json(folder / "machine.json")["checks"]["duplicate"]["status"] == "FAIL"
    assert not (folder / "kie-job.json").exists()


def test_unrelated_post_does_not_block_design(folder):
    write_json(folder / "slot-plan.json", {"publish_at": iso(NOW)})
    write_json(folder / "copy.json", {"title": "«Милан» сменил тренера", "paragraphs": []})
    posts = [{"text": "Кейн продлил контракт с «Баварией»", "date": NOW - timedelta(hours=2)}]
    assert pipeline._before_design(folder, posts) is None
