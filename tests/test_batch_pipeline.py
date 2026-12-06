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
    write_json(
        run / "emoji.json",
        {"title_emoji": {"custom_emoji_id": "5454244244103372474", "fallback": "🏴", "tags": ["liverpool"]}},
    )
    single = pipeline.write_critic_brief(run).read_text(encoding="utf-8")
    assert "liverpool" in single
    assert "5454244244103372474" not in single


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


def test_prepare_replaces_a_failed_story_with_the_next(tmp_path: Path, monkeypatch):
    from argparse import Namespace

    run = tmp_path / "run"
    run.mkdir()
    write_json(run / "candidates.json", {"items": []})
    write_json(run / "story.json", {"title": "только видео", "url": "https://t.me/x/1"})
    write_json(run / "photo.json", {"status": "fail"})
    plan = tmp_path / "day-plan.json"
    slot = {"publish_at": "2026-12-06T20:25:00+03:00", "reason": "regular"}
    write_json(plan, {"date": pipeline.now_msk().date().isoformat(), "slots": [slot], "prepared": []})
    monkeypatch.setattr(pipeline, "DAY_PLAN", plan)
    monkeypatch.setattr(pipeline, "note", lambda *args: None)
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    monkeypatch.setattr(pipeline, "_prepare_one", lambda item: {**item, "run_dir": str(run), "title": "только видео"})
    monkeypatch.setattr(pipeline, "_keep_rhythm", lambda items: [])
    calls = {"produce": 0, "scout": 0}

    def produce(item):
        calls["produce"] += 1
        if calls["produce"] == 1:
            item["status"] = "machine_fail"
            item["failed_checks"] = ["photo"]
        else:
            item["status"] = "ready"
            item["title"] = "следующая новость"
        return item

    def scout(run_dir):
        calls["scout"] += 1
        assert not (run / "story.json").exists()
        assert (run / "candidates.json").exists()
        return {"status": "ok", "title": "следующая новость"}, 0

    monkeypatch.setattr(pipeline, "_produce_one", produce)
    monkeypatch.setattr(pipeline, "scout_run", scout)
    assert pipeline.stage_prepare(Namespace(skip_regular=False, workers=2)) == 0
    assert calls == {"produce": 2, "scout": 1}
    assert read_json(plan)["prepared"] == [str(run)]


def test_prepare_does_not_replace_a_story_waiting_for_copy(tmp_path: Path, monkeypatch):
    from argparse import Namespace

    plan = tmp_path / "day-plan.json"
    slot = {"publish_at": "2026-12-06T10:00:00+03:00", "reason": "regular"}
    write_json(plan, {"date": pipeline.now_msk().date().isoformat(), "slots": [slot], "prepared": []})
    monkeypatch.setattr(pipeline, "DAY_PLAN", plan)
    monkeypatch.setattr(pipeline, "note", lambda *args: None)
    monkeypatch.setattr(pipeline, "_prepare_one", lambda item: {**item, "run_dir": "memory/runs/R", "title": "новость"})
    monkeypatch.setattr(pipeline, "_keep_rhythm", lambda items: [])
    monkeypatch.setattr(pipeline, "_produce_one", lambda item: item.update(status="needs_llm_copy") or item)
    monkeypatch.setattr(pipeline, "scout_run", lambda run_dir: (_ for _ in ()).throw(AssertionError("scout")))
    assert pipeline.stage_prepare(Namespace(skip_regular=False, workers=1)) == 0


def test_replace_after_reject_wipes_the_post_and_picks_the_next(tmp_path: Path, monkeypatch):
    from argparse import Namespace

    run = tmp_path / "run"
    run.mkdir()
    write_json(run / "slot-plan.json", {"publish_at": "2026-12-06T20:25:00+03:00", "reason": "regular"})
    write_json(run / "story.json", {"title": "только видео", "url": "https://t.me/x/1"})
    write_json(run / "candidates.json", {"items": []})
    write_json(run / "critic.json", {"verdict": "REJECT", "issues": ["видео"]})
    monkeypatch.setattr(pipeline, "resolve", lambda value: run)
    monkeypatch.setattr(pipeline, "note", lambda *args: None)

    def scout(run_dir):
        assert not (run / "critic.json").exists()
        assert not (run / "story.json").exists()
        assert (run / "candidates.json").exists()
        assert (run / "slot-plan.json").exists()
        return {"status": "ok", "title": "следующая новость"}, 0

    monkeypatch.setattr(pipeline, "scout_run", scout)
    monkeypatch.setattr(pipeline, "_produce_one", lambda item: item.update(status="ready", title="следующая новость") or item)
    assert pipeline.stage_replace(Namespace(run_dir=str(run))) == 0


def test_prepare_walks_the_whole_pool_until_four_can_be_filled(tmp_path: Path, monkeypatch):
    from argparse import Namespace

    run = tmp_path / "run"
    run.mkdir()
    write_json(run / "candidates.json", {"items": []})
    plan = tmp_path / "day-plan.json"
    slot = {"publish_at": "2026-12-06T20:25:00+03:00", "reason": "regular"}
    write_json(plan, {"date": pipeline.now_msk().date().isoformat(), "slots": [slot], "prepared": []})
    monkeypatch.setattr(pipeline, "DAY_PLAN", plan)
    monkeypatch.setattr(pipeline, "note", lambda *args: None)
    monkeypatch.setattr(pipeline, "resolve", lambda value: Path(value))
    monkeypatch.setattr(pipeline, "_prepare_one", lambda item: {**item, "run_dir": str(run), "title": "первый"})
    monkeypatch.setattr(pipeline, "_keep_rhythm", lambda items: [])
    calls = {"produce": 0, "scout": 0}

    def produce(item):
        calls["produce"] += 1
        if calls["produce"] < 6:
            item["status"] = "machine_fail"
            item["failed_checks"] = ["photo"]
        else:
            item["status"] = "ready"
            item["title"] = "шестая новость"
        return item

    def scout(run_dir):
        calls["scout"] += 1
        return {"status": "ok", "title": f"новость {calls['scout']}"}, 0

    monkeypatch.setattr(pipeline, "_produce_one", produce)
    monkeypatch.setattr(pipeline, "scout_run", scout)
    assert pipeline.stage_prepare(Namespace(skip_regular=False, workers=1)) == 0
    assert calls == {"produce": 6, "scout": 5}


def test_scout_widens_the_pool_when_the_fresh_list_is_used_up(tmp_path: Path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    write_json(run / "candidates.json", {"items": [], "widened": False})
    monkeypatch.setattr(pipeline, "resolve", lambda value: run)
    monkeypatch.setattr(pipeline, "report", lambda *args, **kwargs: None)
    monkeypatch.setattr(pipeline, "note", lambda *args: None)
    calls = []

    def fake_run(script, *args):
        calls.append((script, args))
        if script == "pick_story.py" and sum(item[0] == "pick_story.py" for item in calls) == 1:
            return 2, "NO_NEWS"
        if script == "fetch_news.py" and "--widen" in args:
            write_json(run / "candidates.json", {"items": [{"url": "https://t.me/a/2"}], "widened": True})
            return 0, "candidates=20"
        if script == "pick_story.py":
            write_json(run / "story.json", {"title": "более старая", "url": "https://t.me/a/2", "clubs": [], "action": "news"})
            return 0, "selected"
        return 0, "ok"

    monkeypatch.setattr(pipeline, "run", fake_run)
    payload, code = pipeline.scout_run(str(run))
    assert code == 0
    assert payload["title"] == "более старая"
    assert ("fetch_news.py", ("--run-dir", str(run), "--widen")) in calls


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
    seen = []
    monkeypatch.setattr(pipeline, "_prepare_one", lambda slot: seen.append(slot["reason"]) or {**slot, "status": "no_news"})
    code = pipeline.stage_prepare(Namespace(skip_regular=True, workers=2))
    assert code == 2
    assert seen == ["ad_overwrite"]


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
    assert pipeline.stage_release(None) == 0
    assert published == [runs[0]]
    assert ("lock_slot.py", ("--run-dir", runs[1], "--status", "skipped")) in freed
