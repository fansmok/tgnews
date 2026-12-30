import sys
from datetime import datetime, timedelta
from pathlib import Path

from newsagent import difficulties
from newsagent.difficulties import collect_difficulties, report_difficulty
from newsagent.runtime import MSK, read_json, write_json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import pipeline  # noqa: E402


def _expected(run_dir: Path, queue: Path, kind: str = "no_news") -> None:
    report_difficulty(
        run_dir,
        role="fn-scout",
        run_id=run_dir.name,
        status="difficulty",
        category="expected",
        summary="нет неопубликованной новости за день",
        kind=kind,
        queue_path=queue,
    )


def test_expected_situation_does_not_wake_the_fixer(tmp_path: Path):
    queue = tmp_path / "queue.md"
    queue.write_text("# Pipeline fix queue\n", encoding="utf-8")
    run = tmp_path / "R-1"
    _expected(run, queue)
    brief = collect_difficulties(run, noise_path=tmp_path / "noise.json", queue_path=queue)
    assert brief["difficulties"] == 0
    assert brief["expected"] == ["no_news"]
    assert "status: open" not in queue.read_text(encoding="utf-8")


def test_expected_situation_three_days_in_a_week_goes_to_the_fixer(tmp_path: Path, monkeypatch):
    queue = tmp_path / "queue.md"
    queue.write_text("# Pipeline fix queue\n", encoding="utf-8")
    noise = tmp_path / "noise.json"
    start = datetime(2026, 12, 1, 10, 0, tzinfo=MSK)
    results = []
    for day in range(3):
        monkeypatch.setattr(difficulties, "now_msk", lambda day=day: start + timedelta(days=day))
        run = tmp_path / f"R-{day}"
        _expected(run, queue)
        _expected(run, queue)
        results.append(collect_difficulties(run, noise_path=noise, queue_path=queue)["difficulties"])
    assert results == [0, 0, 1]
    assert "recurring" in queue.read_text(encoding="utf-8")
    assert "no_news" not in read_json(noise)


def test_batch_brief_collects_every_slot(tmp_path: Path):
    queue = tmp_path / "queue.md"
    queue.write_text("# Pipeline fix queue\n", encoding="utf-8")
    first, last = tmp_path / "R-1", tmp_path / "R-2"
    report_difficulty(
        first, role="fn-design", run_id="R-1", status="difficulty", summary="фото не найдено", queue_path=queue
    )
    report_difficulty(last, role="fn-publish", run_id="R-2", status="none", queue_path=queue)
    brief = collect_difficulties(last, [first], noise_path=tmp_path / "noise.json", queue_path=queue)
    assert brief["difficulties"] == 1
    assert "фото не найдено" in (last / "fixer-brief.md").read_text(encoding="utf-8")


def test_critic_brief_names_crests_by_club_not_by_flag(tmp_path: Path):
    run = tmp_path / "run"
    write_json(run / "story.json", {"title": "Liverpool want Araujo", "summary": "47 млн фунтов", "clubs": ["liverpool", "barcelona"]})
    write_json(run / "copy.json", {"source_text": "Liverpool want Araujo. 47 млн фунтов"})
    write_json(run / "caption.json", {"plain": "🏴 🇪🇸 «Ливерпуль» хочет Араухо"})
    write_json(
        run / "emoji.json",
        {
            "title_emoji": [
                {"custom_emoji_id": "5454244244103372474", "fallback": "🏴", "tags": ["liverpool"]},
                {"custom_emoji_id": "5456199390525923146", "fallback": "🇪🇸", "tags": ["barcelona"]},
            ]
        },
    )
    write_json(run / "design.json", {"file": "designed.jpg", "engine": "nano-banana-2-1"})
    text = pipeline.write_critic_brief(run).read_text(encoding="utf-8")
    assert "liverpool, barcelona" in text
    assert "5454244244103372474" not in text
    assert text.count("47 млн фунтов") == 1


def _machine(run: Path, failed: dict) -> None:
    checks = {name: {"status": "FAIL", "detail": detail} for name, detail in failed.items()}
    write_json(run / "machine.json", {"status": "FAIL" if failed else "PASS", "checks": checks})


def test_auto_rework_fixes_copy_and_stops_on_final_checks(tmp_path: Path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    monkeypatch.setattr(pipeline, "report", lambda *args, **kwargs: None)
    calls = []

    def fake_copy(run_dir_rel, copy_ready=None):
        calls.append("copy")
        _machine(run, {})
        return {"problems": []}

    monkeypatch.setattr(pipeline, "copy_chain", fake_copy)
    monkeypatch.setattr(pipeline, "design_chain", lambda *args, **kwargs: calls.append("design") or {"problems": []})
    monkeypatch.setattr(pipeline, "summary", lambda run_dir, copy, design: {"machine": read_json(run / "machine.json")["status"]})
    _machine(run, {"bold_spans": "put at least one key fact in the body and mark it"})
    payload = {"failed_checks": {"bold_spans": "x"}, "machine": "FAIL"}
    payload, code = pipeline._auto_rework(str(run), payload, 1)
    assert code == 0 and calls == ["copy"]
    assert read_json(run / "rework.json")["issues"] == ["bold_spans: put at least one key fact in the body and mark it"]

    calls.clear()
    payload, code = pipeline._auto_rework(str(run), {"failed_checks": {"memory": "x"}, "machine": "FAIL"}, 1)
    assert code == 1 and calls == []


def test_parallel_slots_keep_one_comment_in_a_row(tmp_path: Path, monkeypatch):
    import write_voice
    monkeypatch.setattr(write_voice, "voice_config", lambda: {"gap": 1})
    items = []
    for stamp in ("1000", "1400", "1700"):
        run = tmp_path / f"R-20261204-{stamp}-reg"
        write_json(run / "voice.json", {"comment": "Уступят? 👍 — да", "reason": "poll", "engine": "gemini"})
        write_json(run / "machine.json", {"status": "PASS"})
        items.append({"run_dir": str(run), "publish_at": f"2026-12-04T{stamp[:2]}:{stamp[2:]}:00+03:00", "status": "ready"})
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    monkeypatch.setattr(pipeline, "run", lambda *args: (0, ""))
    monkeypatch.setattr(pipeline, "summary", lambda *args: {"machine": "PASS"})
    dropped = pipeline._keep_rhythm(list(reversed(items)))
    assert dropped == [items[1]["publish_at"]]
    comments = [read_json(Path(item["run_dir"]) / "voice.json")["comment"] for item in items]
    assert [bool(comment) for comment in comments] == [True, False, True]


def test_prepare_can_skip_regular_slots(tmp_path: Path, monkeypatch):
    from argparse import Namespace

    plan = tmp_path / "day-plan.json"
    slots = [
        {"publish_at": "2026-12-04T10:00:00+03:00", "reason": "regular"},
        {"publish_at": "2026-12-04T23:00:00+03:00", "reason": "ad_overwrite"},
    ]
    write_json(plan, {"date": pipeline.now_msk().date().isoformat(), "slots": slots, "prepared": []})
    monkeypatch.setattr(pipeline, "DAY_PLAN", plan)
    monkeypatch.setattr(pipeline, "note", lambda *args: None)
    monkeypatch.setattr(pipeline, "adopt_channel", lambda: {"status": "skipped"})
    monkeypatch.setattr(pipeline, "occupied_slots", lambda _conn: set())
    seen = []
    monkeypatch.setattr(pipeline, "_prepare_one", lambda slot, fresh=False: seen.append(slot["reason"]) or {**slot, "status": "no_news"})
    code = pipeline.stage_prepare(Namespace(skip_regular=True, workers=2))
    assert code == 2
    assert seen == ["ad_overwrite"]


def test_produce_does_not_redraw_a_minute_already_on_the_channel(tmp_path: Path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    write_json(run / "slot-plan.json", {"publish_at": "2026-12-04T10:00:00+03:00"})
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    monkeypatch.setattr(
        pipeline,
        "_channel_snapshot",
        lambda: ({pipeline.parse_iso("2026-12-04T10:00:00+03:00")}, []),
    )
    called = []
    monkeypatch.setattr(pipeline, "copy_chain", lambda *args, **kwargs: called.append("copy") or {"problems": []})
    monkeypatch.setattr(pipeline, "design_chain", lambda *args, **kwargs: called.append("design") or {"problems": []})
    payload, code = pipeline.produce_run(str(run))
    assert code == 2
    assert payload["status"] == "slot_busy"
    assert called == []


def test_prepare_skips_a_minute_already_on_the_channel(tmp_path: Path, monkeypatch):
    from argparse import Namespace

    plan = tmp_path / "day-plan.json"
    slots = [{"publish_at": "2026-12-04T10:00:00+03:00", "reason": "regular"}]
    write_json(plan, {"date": pipeline.now_msk().date().isoformat(), "slots": slots, "prepared": []})
    monkeypatch.setattr(pipeline, "DAY_PLAN", plan)
    monkeypatch.setattr(pipeline, "note", lambda *args: None)
    monkeypatch.setattr(pipeline, "adopt_channel", lambda: {"status": "ok"})
    monkeypatch.setattr(pipeline, "occupied_slots", lambda _conn: {pipeline.parse_iso(slots[0]["publish_at"])})
    seen = []
    monkeypatch.setattr(pipeline, "_prepare_one", lambda slot, fresh=False: seen.append(slot) or {**slot, "title": "x"})
    code = pipeline.stage_prepare(Namespace(skip_regular=False, workers=2))
    assert code == 2
    assert seen == []


def test_critic_brief_reads_a_single_title_emoji_object(tmp_path: Path):
    run = tmp_path / "R-emoji"
    run.mkdir()
    write_json(run / "story.json", {"title": "Дерби", "summary": "", "clubs": ["man-utd", "man-city"]})
    write_json(run / "copy.json", {"title": "Дерби", "source_text": "Матч"})
    write_json(run / "emoji.json", {"title_emoji": {"tags": ["man-utd"], "fallback": "🔴"}})
    write_json(run / "design.json", {"file": "designed.jpg", "engine": "photo"})
    write_json(run / "photo-kind.json", {"facts": ["Сити выше"], "numbers": ["12", "9"]})
    (run / "caption.html").write_text("пост", encoding="utf-8")
    brief = pipeline.write_critic_brief(run).read_text(encoding="utf-8")
    assert "man-utd" in brief
    assert "Клубы сюжета: man-utd, man-city" in brief
    assert "Цифры источника: 12, 9" in brief
    assert "Сити выше" in brief
    assert "сначала смысл" in brief
    assert "из поста неясно, что случилось" in brief
    assert "Итог матча решай по смыслу" in brief
    assert "Порог итога матча: 0.5 ч." in brief


def test_replace_prepares_another_story_once(tmp_path: Path, monkeypatch):
    run = tmp_path / "R-old"
    run.mkdir()
    write_json(run / "story.json", {"title": "Старый сюжет", "url": "https://t.me/x/1"})
    write_json(run / "slot-plan.json", {"publish_at": "2026-12-07T00:00:00+03:00", "reason": "ad_overwrite"})
    rejected = []
    monkeypatch.setattr(pipeline, "remember_story", lambda conn, story, status: rejected.append((story["url"], status)))
    monkeypatch.setattr(pipeline, "connect", lambda path: None)

    def prepare(slot, fresh=False):
        assert slot["publish_at"] == "2026-12-07T00:00:00+03:00"
        assert fresh is True
        new = tmp_path / "R-new"
        new.mkdir()
        return {"publish_at": slot["publish_at"], "reason": slot["reason"], "run_dir": str(new), "title": "Новый сюжет"}

    produced = []
    monkeypatch.setattr(pipeline, "_prepare_one", prepare)
    monkeypatch.setattr(pipeline, "_produce_one", lambda item: produced.append(item["title"]) or {**item, "status": "ready"})
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    code = pipeline.stage_replace(type("Args", (), {"run_dir": str(run)})())
    assert code == 0
    assert rejected == [("https://t.me/x/1", "rejected")]
    assert produced == ["Новый сюжет"]
    assert read_json(tmp_path / "R-new" / "replaced.json")["title"] == "Старый сюжет"
    again = pipeline.stage_replace(type("Args", (), {"run_dir": str(tmp_path / "R-new")})())
    assert again == 2


def test_replace_stops_after_the_limit(tmp_path: Path, monkeypatch):
    run = tmp_path / "R-old"
    run.mkdir()
    write_json(run / "story.json", {"title": "Старый сюжет", "url": "https://t.me/x/1"})
    write_json(run / "slot-plan.json", {"publish_at": "2026-12-07T00:00:00+03:00", "reason": "ad_overwrite"})
    write_json(run / "replaced.json", {"title": "Ещё старше", "url": "https://t.me/x/0", "attempt": pipeline.REPLACEMENT_LIMIT})
    called = []
    monkeypatch.setattr(pipeline, "_prepare_one", lambda slot: called.append(slot) or {})
    code = pipeline.stage_replace(type("Args", (), {"run_dir": str(run)})())
    assert code == 2
    assert called == []


def test_release_replaces_a_channel_duplicate(tmp_path: Path, monkeypatch, capsys):
    today = pipeline.now_msk().date().isoformat()
    run = tmp_path / "R-dup"
    run.mkdir()
    write_json(run / "machine.json", {"status": "PASS"})
    write_json(run / "story.json", {"title": "Уже было"})
    write_json(run / "slot-plan.json", {"publish_at": "2026-12-07T16:00:00+03:00"})
    write_json(run / "critic.json", {"verdict": "PASS"})
    plan = tmp_path / "day-plan.json"
    write_json(plan, {"date": today, "slots": [], "prepared": [str(run)]})
    monkeypatch.setattr(pipeline, "DAY_PLAN", plan)
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    monkeypatch.setattr(
        pipeline,
        "publish_run",
        lambda rel: ({"status": "duplicate", "publish_at": "2026-12-07T16:00:00+03:00"}, 1),
    )
    monkeypatch.setattr(pipeline, "finish_runs", lambda rels: {"stage": "finish", "fixer": "needed"})
    monkeypatch.setattr(
        pipeline,
        "_replace_failed",
        lambda rel: {
            "status": "ready",
            "run_dir": str(tmp_path / "R-next"),
            "publish_at": "2026-12-07T16:00:00+03:00",
            "title": "Другая новость",
            "replaced": "Уже было",
        },
    )
    assert pipeline.stage_release(None) == 0
    payload = __import__("json").loads(capsys.readouterr().out)
    assert payload["status"] == "needs_critic"
    assert payload["replacements"][0]["title"] == "Другая новость"
    assert payload["published"] == 0


def test_release_returns_a_replacement_story_for_the_critic(tmp_path: Path, monkeypatch, capsys):
    today = pipeline.now_msk().date().isoformat()
    run = tmp_path / "R-reject"
    run.mkdir()
    write_json(run / "machine.json", {"status": "PASS"})
    write_json(run / "story.json", {"title": "Опрос"})
    write_json(run / "slot-plan.json", {"publish_at": "2026-12-07T00:30:00+03:00"})
    write_json(run / "critic.json", {"verdict": "REJECT"})
    plan = tmp_path / "day-plan.json"
    write_json(plan, {"date": today, "slots": [], "prepared": [str(run)]})
    monkeypatch.setattr(pipeline, "DAY_PLAN", plan)
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    monkeypatch.setattr(pipeline, "publish_run", lambda rel: (_ for _ in ()).throw(AssertionError("rejected post published")))
    monkeypatch.setattr(pipeline, "finish_runs", lambda rels: {"stage": "finish", "fixer": "needed"})
    monkeypatch.setattr(
        pipeline,
        "_replace_failed",
        lambda rel: {
            "status": "ready",
            "run_dir": str(tmp_path / "R-next"),
            "publish_at": "2026-12-07T00:30:00+03:00",
            "title": "Другая новость",
            "replaced": "Опрос",
        },
    )
    assert pipeline.stage_release(None) == 0
    payload = __import__("json").loads(capsys.readouterr().out)
    assert payload["status"] == "needs_critic"
    assert payload["replacements"][0]["title"] == "Другая новость"
    assert "fixer" in payload and payload["fixer"] == "skip"


def test_release_publishes_only_pass_and_frees_rejected_slots(tmp_path: Path, monkeypatch):
    today = pipeline.now_msk().date().isoformat()
    runs = []
    for name, verdict in (("R-pass", "PASS"), ("R-reject", "REJECT")):
        run = tmp_path / name
        write_json(run / "machine.json", {"status": "PASS"})
        write_json(run / "story.json", {"title": name})
        write_json(run / "slot-plan.json", {"publish_at": "2026-12-04T10:00:00+03:00"})
        write_json(run / "critic.json", {"verdict": verdict})
        runs.append(str(run))
    plan = tmp_path / "day-plan.json"
    write_json(plan, {"date": today, "slots": [], "prepared": runs})
    monkeypatch.setattr(pipeline, "DAY_PLAN", plan)
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    freed = []
    monkeypatch.setattr(pipeline, "run", lambda script, *args: freed.append((script, args)) or (0, ""))
    published = []
    monkeypatch.setattr(
        pipeline,
        "publish_run",
        lambda rel: published.append(rel) or ({"status": "scheduled", "publish_at": "2026-12-04T10:00:00+03:00"}, 0),
    )
    monkeypatch.setattr(pipeline, "finish_runs", lambda rels: {"stage": "finish", "difficulties": 0, "fixer": "skip"})
    monkeypatch.setattr(
        pipeline,
        "_replace_failed",
        lambda rel: {"status": "no_news", "run_dir": rel, "publish_at": "", "title": "", "replaced": ""},
    )
    assert pipeline.stage_release(None) == 0
    assert published == [runs[0]]
    assert ("lock_slot.py", ("--run-dir", runs[1], "--status", "skipped")) in freed


def test_release_retries_a_slot_left_without_a_verdict(tmp_path: Path, monkeypatch, capsys):
    today = pipeline.now_msk().date().isoformat()
    run = tmp_path / "R-2025"
    run.mkdir()
    write_json(run / "machine.json", {"status": "FAIL"})
    write_json(run / "story.json", {"title": "Ювентус и конспекты Реала"})
    write_json(run / "slot-plan.json", {"publish_at": "2026-12-11T20:25:00+03:00", "reason": "regular"})
    plan = tmp_path / "day-plan.json"
    write_json(plan, {"date": today, "slots": [], "prepared": [str(run)]})
    monkeypatch.setattr(pipeline, "DAY_PLAN", plan)
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    monkeypatch.setattr(pipeline, "publish_run", lambda rel: (_ for _ in ()).throw(AssertionError("post without a verdict")))
    monkeypatch.setattr(pipeline, "finish_runs", lambda rels: {"stage": "finish", "fixer": "needed", "difficulties": 1})
    monkeypatch.setattr(
        pipeline,
        "_replace_failed",
        lambda rel: {
            "status": "ready",
            "run_dir": str(tmp_path / "R-next"),
            "publish_at": "2026-12-11T20:25:00+03:00",
            "title": "Другая новость на 20:25",
            "replaced": "Ювентус и конспекты Реала",
        },
    )
    assert pipeline.stage_release(None) == 0
    payload = __import__("json").loads(capsys.readouterr().out)
    assert payload["status"] == "needs_critic"
    assert payload["replacements"][0]["publish_at"] == "2026-12-11T20:25:00+03:00"
    assert payload["fixer"] == "skip"


def test_kie_billing_does_not_reject_the_story(tmp_path: Path, monkeypatch):
    run = tmp_path / "R-bill"
    run.mkdir()
    write_json(run / "story.json", {"title": "Новость", "url": "https://t.me/x/9"})
    write_json(run / "slot-plan.json", {"publish_at": "2026-12-11T15:00:00+03:00"})
    write_json(run / "design.json", {"status": "fail", "flux_error": "Credits insufficient : balance isn’t enough"})
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    monkeypatch.setattr(pipeline, "_release_picked", lambda story: None)
    called = []
    monkeypatch.setattr(pipeline, "_prepare_one", lambda slot: called.append(slot) or {})
    monkeypatch.setattr(pipeline, "remember_story", lambda *args, **kwargs: called.append("remember"))
    result = pipeline._replace_failed(str(run))
    assert result["status"] == "billing"
    assert called == []


def test_same_day_finish_is_idempotent_for_recurring_expected_events(tmp_path, monkeypatch):
    queue, noise = tmp_path / "queue.md", tmp_path / "noise.json"
    runs = []
    for day in (1, 2, 3):
        monkeypatch.setattr(difficulties, "now_msk", lambda d=day: datetime(2026, 12, d, 10, tzinfo=MSK))
        run = tmp_path / f"R-{day}"
        runs.append(run)
        _expected(run, queue)
        other = tmp_path / f"R-{day}-2"
        _expected(other, queue)
        for _ in range(2):
            brief = collect_difficulties(run, [other], noise_path=noise, queue_path=queue)
            assert brief["difficulties"] == int(day == 3)
            assert brief["expected"] == ["no_news"]
    assert queue.read_text().count("status: open") == 1
    monkeypatch.setattr(difficulties, "now_msk", lambda: datetime(2026, 12, 4, 10, tzinfo=MSK))
    collect_difficulties(runs[0], noise_path=noise, queue_path=queue)
    assert "no_news" not in read_json(noise)
