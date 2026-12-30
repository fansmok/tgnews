"""Регрессия: отбраковка сюжета не должна съедать бюджет следующей новости."""
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw

from newsagent import flux, runtime, telegram_user
from newsagent.checks import critic_approved, draft_fingerprint, review_fingerprint
from newsagent.kie_jobs import SlotSpent, cover_report, record_replacement
from newsagent.runtime import MSK, iso, read_json, write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import compose_photo
import critic_verdict
import open_post
import pipeline
import publish
import review_photo
import validate_post


NOW = datetime.now(MSK).replace(hour=15, minute=0, second=0, microsecond=0)
AT = NOW + timedelta(minutes=30)
TITLE = "Клуб продлил контракт с тренером до 2028 года"


@pytest.fixture
def calls(tmp_path, monkeypatch):
    requests = []
    monkeypatch.setattr(runtime, "_OFFSET", timedelta())
    monkeypatch.setenv("PUBLISH_ALLOW", "no")
    monkeypatch.setenv("KIE_API_KEY", "test")
    monkeypatch.setenv("KIE_MODEL", "nano-banana-2-1")
    monkeypatch.setenv("KIE_MODELS", "")
    for module in (pipeline, open_post, publish):
        monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
        monkeypatch.setattr(module, "now_msk", lambda: NOW)
    monkeypatch.setattr(pipeline, "DAY_PLAN", tmp_path / "memory/day-plan.json")
    monkeypatch.setattr(pipeline, "HANDOFF", tmp_path / "handoff.md")
    monkeypatch.setattr(pipeline, "_channel_snapshot", lambda: (set(), []))
    monkeypatch.setattr(pipeline, "_prepare_photo", lambda *a: {"problems": [], "notes": []})
    monkeypatch.setattr(pipeline, "_write_copy", lambda *a: {"problems": []})
    monkeypatch.setattr(pipeline, "_finish_copy", lambda *a: {"problems": []})
    monkeypatch.setattr(pipeline, "finish_runs", lambda *a: {"fixer": "skip"})
    monkeypatch.setattr(flux, "_auth", lambda: {})
    monkeypatch.setattr(flux, "upload_image", lambda p: "source")
    monkeypatch.setattr(flux, "upload_reference_cached", lambda p: "style")
    monkeypatch.setattr(flux, "_wait", lambda task_id, timeout: "result")
    monkeypatch.setattr(flux, "_save_card", lambda url, dest, side: picture(dest, "blue", side))

    def post(url, **kwargs):
        assert url == flux.API + "/api/v1/jobs/createTask"
        requests.append(kwargs["json"])
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json={"code": 200, "data": {"taskId": f"task-{len(requests)}"}})

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("unexpected network"))

    def local(script, *args):
        module = {"compose_photo.py": compose_photo, "review_photo.py": review_photo,
                  "validate_post.py": validate_post}[script]
        with monkeypatch.context() as patch:
            patch.setattr(sys, "argv", [script, *args])
            return module.main(), "ok"

    monkeypatch.setattr(pipeline, "run", local)
    return requests


def picture(path, color="green", side=600):
    img = Image.new("RGB", (side, side), "white")
    ImageDraw.Draw(img).rectangle((20, 20, 580, 420), fill=color)
    img.save(path)


def news(tmp_path, n=1, at=AT, reason="regular"):
    folder = tmp_path / "memory/runs" / f"R-{at:%Y%m%d-%H%M}-{reason[:3]}"
    title = TITLE if n == 1 else f"Форвард вернулся в команду после пропуска {n} туров"
    for name, data in {
        "context": {"run_id": folder.name, "profile": "football"},
        "ads": {"items": []},
        "story": {"title": title, "url": f"https://t.me/demo/{n}", "source_kind": "telegram",
                  "published_at": iso(NOW), "action": "contract" if n == 1 else "news"},
        "copy": {"title": title, "paragraphs": []},
        "photo": {"status": "ok", "file": "photo.jpg", "width": 600, "height": 600},
        "emoji": {"title_emoji": {"set_name": "unicode_fallback", "fallback": "⚽"}},
        "voice": {"comment": None},
        "memory-decision": {"duplicate": False},
        "slot-plan": {"publish_at": iso(at), "reason": reason, "batch_defer": True},
    }.items():
        write_json(folder / f"{name}.json", data)
    picture(folder / "photo.jpg", "green" if n == 1 else "red")
    return folder


def decide(folder, verdict, *flags, review=None):
    code = (folder / "critic-brief.md").read_text().splitlines()[0].split()[-1]
    argv = ["critic", "--run-dir", str(folder), "--review", review or code, "--verdict", verdict, *flags]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "argv", argv)
        return critic_verdict.main()


def draft(folder):
    payload, code = pipeline.produce_run(str(folder))
    assert code == 0 and payload["machine"] == "PASS" and payload["phase"] == "draft", payload
    assert "ЧЕРНОВИК" in (folder / "critic-brief.md").read_text()


def reset_slot(folder, monkeypatch):
    plan = read_json(folder / "slot-plan.json")
    monkeypatch.setattr(sys, "argv", ["open_post", "--publish-at", plan["publish_at"],
                                      "--reason", plan["reason"], "--fresh"])
    assert open_post.main() == 0


def test_only_independent_text_approval_can_spend_then_final_pass_required(tmp_path, calls):
    folder = news(tmp_path)
    draft(folder)
    before = draft_fingerprint(folder)[:12]
    assert compose_photo.compose(folder) == 1
    assert decide(folder, "PASS") == 1
    assert publish.publish(folder) == 1 and not calls
    assert decide(folder, "APPROVE_TEXT") == 0
    assert len(calls) == 1 and not critic_approved(folder)
    assert decide(folder, "APPROVE_TEXT") == 1
    assert decide(folder, "PASS", review=before) == 1
    assert publish.publish(folder) == 1
    assert decide(folder, "PASS", review=review_fingerprint(folder)[:12]) == 0
    assert publish.publish(folder) == 0 and len(calls) == 1
    assert read_json(folder / "publish-result.json")["status"] == "dry_run"


@pytest.mark.parametrize("case", ["text", "photo", "slot", "voice", "rejected"])
def test_changed_or_rejected_draft_cannot_spend(tmp_path, calls, case):
    folder = news(tmp_path)
    draft(folder)
    if case == "text":
        write_json(folder / "copy.json", {"title": "Другая новость"})
    elif case == "photo":
        picture(folder / "photo.jpg", "yellow")
    elif case == "slot":
        write_json(folder / "slot-plan.json", {"publish_at": iso(AT + timedelta(hours=1)), "reason": "regular"})
    elif case == "voice":
        write_json(folder / "voice.json", {"comment": "Согласен"})
    else:
        assert decide(folder, "REJECT", "--issue", "нет события") == 0
    assert decide(folder, "APPROVE_TEXT") == 1 and not calls


def test_machine_rejects_invented_numbers_before_payment(tmp_path, calls):
    folder = news(tmp_path)
    write_json(folder / "copy.json", {"title": TITLE.replace("2028", "2035")})
    result, code = pipeline.produce_run(str(folder))
    assert code == 1 and "source_numbers" in result["failed_checks"] and not calls


@pytest.mark.parametrize("stage", ["draft", "final"])
def test_release_with_missing_verdict_preserves_current_work(tmp_path, calls, stage, monkeypatch, capsys):
    folder = news(tmp_path)
    draft(folder)
    if stage == "final":
        assert decide(folder, "APPROVE_TEXT") == 0
    write_json(pipeline.DAY_PLAN, {"date": NOW.date().isoformat(), "prepared": [str(folder)]})
    monkeypatch.setattr(pipeline, "_replace_failed", lambda *a: pytest.fail("discarded without a verdict"))
    capsys.readouterr()
    assert pipeline.stage_release(None) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["replacements"][0]["status"] == "ready" and len(calls) == int(stage == "final")


@pytest.mark.parametrize("case", ["late", "taken", "duplicate", "unavailable", "cancelled"])
def test_late_change_blocks_generation(tmp_path, calls, monkeypatch, case):
    folder = news(tmp_path, reason="ad_overwrite" if case == "cancelled" else "regular")
    draft(folder)
    monkeypatch.setenv("PUBLISH_ALLOW", "yes")
    monkeypatch.setenv("NEWS_CHANNEL_ID", "@demo")
    monkeypatch.setenv("PUBLISH_BACKEND", "user")
    if case == "late":
        monkeypatch.setattr(publish, "now_msk", lambda: AT + timedelta(hours=1))

    def posts(chat):
        if case == "unavailable":
            raise OSError("offline")
        return [{"id": 1, "text": TITLE, "date": AT if case == "taken" else NOW, "scheduled": True}]

    monkeypatch.setattr(telegram_user, "channel_posts", posts)
    assert decide(folder, "APPROVE_TEXT") == 2 and not calls
    if case == "duplicate":
        assert "duplicate" in read_json(folder / "machine.json")["checks"]
    else:
        assert read_json(folder / "cover-stop.json")["status"] == {
            "taken": "slot_busy", "late": "abort_too_late", "cancelled": "abort_ad_changed",
            "unavailable": "channel_unavailable"}[case]


def test_two_ad_slots_five_candidates_only_two_generations(tmp_path, calls, monkeypatch):
    from newsagent.schedule import overwrite_minutes

    ads = [{"time": iso(NOW - timedelta(minutes=30)), "kind": "regular"}]
    times = sorted(overwrite_minutes(ads))
    assert len(times) == 2
    folders = []
    for i, at in enumerate(times):
        folder = news(tmp_path, 1 + i, at, "ad_overwrite")
        write_json(folder / "ads.json", {"items": ads})
        draft(folder)
        if i == 0:
            assert decide(folder, "REJECT", "--issue", "не указан повод") == 0
            record_replacement(folder)
            reset_slot(folder, monkeypatch)
            folder = news(tmp_path, 3, at, "ad_overwrite")
            write_json(folder / "ads.json", {"items": ads})
            draft(folder)
            assert not calls
        assert decide(folder, "APPROVE_TEXT") == 0
        assert decide(folder, "REJECT", "--issue", "ошибка на обложке") == 0
        record_replacement(folder)
        reset_slot(folder, monkeypatch)
        folder = news(tmp_path, 4 + i, at, "ad_overwrite")
        write_json(folder / "ads.json", {"items": ads})
        draft(folder)
        assert decide(folder, "APPROVE_TEXT") == 0
        assert read_json(folder / "design.json")["fallback_reason"] == "slot_budget"
        assert (folder / "designed.jpg").read_bytes() == (folder / "photo.jpg").read_bytes()
        assert not critic_approved(folder) and decide(folder, "PASS") == 0
        assert publish.publish(folder) == 0
        folders.append(folder)
    rows = cover_report(folders)
    assert len(calls) == len(rows) == 2
    assert [len(row["replaced"]) for row in rows] == [2, 1]
    assert rows[0]["replaced"][0]["kie"] == "none"
    assert all(row["replaced"][-1]["reason"] == "critic: ошибка на обложке" for row in rows)


def test_concurrent_stories_in_same_minute_share_budget(tmp_path, calls):
    barrier = threading.Barrier(2)

    def start(n):
        folder = news(tmp_path, n, reason="regular" if n == 1 else "ad_overwrite")
        barrier.wait(timeout=5)
        try:
            flux.render_card(folder / "photo.jpg", None, TITLE, folder / "designed.jpg", model=flux.MODELS[1])
            return "created"
        except SlotSpent:
            return "spent"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(start, [1, 2])) == ["created", "spent"]
    assert len(calls) == 1


def test_release_keeps_reasons_through_fresh_and_final_delivery(tmp_path, calls, monkeypatch, capsys):
    folder = news(tmp_path)
    draft(folder)
    write_json(pipeline.DAY_PLAN, {"date": NOW.date().isoformat(), "prepared": [str(folder)]})
    candidates = iter([2, 3])
    monkeypatch.setattr(pipeline, "COMPACT", True)
    local = pipeline.run

    def dispatch(script, *args):
        if script == "publish.py":
            return publish.publish(folder), ""
        return local(script, *args)

    def replace(slot, fresh):
        assert fresh
        reset_slot(folder, monkeypatch)
        news(tmp_path, next(candidates))
        return {**slot, "run_dir": str(folder), "title": read_json(folder / "story.json")["title"]}

    def release():
        capsys.readouterr()
        assert pipeline.stage_release(None) == 0
        return json.loads(capsys.readouterr().out.splitlines()[-1])

    monkeypatch.setattr(pipeline, "_prepare_one", replace)
    monkeypatch.setattr(pipeline, "run", dispatch)
    assert decide(folder, "REJECT", "--issue", "нет события") == 0
    assert release()["replacements"][0]["status"] == "ready" and not calls
    assert decide(folder, "APPROVE_TEXT") == 0
    assert decide(folder, "REJECT", "--issue", "ошибка на обложке") == 0
    assert release()["replacements"][0]["status"] == "ready"
    assert decide(folder, "APPROVE_TEXT") == 0 and len(calls) == 1
    assert decide(folder, "PASS") == 0
    report = release()
    assert report["posts"][0]["status"] == "dry_run"
    cover = report["covers"][0]
    assert cover["original"] == "slot_budget"
    assert cover["generated_for"] == cover["replaced"][-1]["title"]
    assert len(cover["task_ref"]) == 16
    assert cover["original_for"] != cover["generated_for"]
    assert cover["started_at"].endswith("+03:00")
    assert [(row["kie"], row["reason"]) for row in cover["replaced"]] == [
        ("none", "critic: нет события"), ("success", "critic: ошибка на обложке")]
    assert "task-1" not in str(report)
    from audit_kie import find_task
    assert not find_task(tmp_path / "memory", "unrelated")
    found, = find_task(tmp_path / "memory", "task-1")
    assert found["replaced"] == cover["replaced"]
    assert found["generated_for"] == cover["generated_for"]
    assert "task-1" not in str(found)


def test_lost_response_blocks_even_a_different_story_on_same_minute(tmp_path, calls, monkeypatch):
    def lost(url, **kwargs):
        calls.append(url)
        raise httpx.ReadTimeout("response lost")

    monkeypatch.setattr(httpx, "post", lost)
    folder = news(tmp_path)
    draft(folder)
    assert decide(folder, "APPROVE_TEXT") == 0
    assert read_json(folder / "design.json")["fallback"] == "source"
    assert decide(folder, "REJECT", "--issue", "нечитаемое изображение") == 0
    reset_slot(folder, monkeypatch)
    news(tmp_path, 2)
    draft(folder)
    assert decide(folder, "APPROVE_TEXT") == 0 and len(calls) == 1
    assert read_json(folder / "design.json")["fallback_reason"] == "slot_budget"


def test_text_rework_never_renders_before_new_approval(tmp_path, calls, monkeypatch):
    from types import SimpleNamespace

    folder = news(tmp_path)
    draft(folder)
    first = draft_fingerprint(folder)[:12]
    assert decide(folder, "REWORK", "--target", "fn-copy", "--issue", "сократить") == 0

    def rewrite(rel):
        write_json(folder / "copy.json", {"title": "Клуб продлил контракт с тренером"})
        write_json(folder / "voice.json", {"comment": None})
        return {"problems": []}

    monkeypatch.setattr(pipeline, "copy_chain", rewrite)
    assert pipeline.stage_rework(SimpleNamespace(run_dir=str(folder), target="fn-copy")) == 0
    assert decide(folder, "APPROVE_TEXT", review=first) == 1 and not calls
    assert decide(folder, "APPROVE_TEXT") == 0 and len(calls) == 1


def test_new_ad_before_approval_rechecks_moved_draft(tmp_path, calls, monkeypatch):
    folder = news(tmp_path)
    draft(folder)
    old = draft_fingerprint(folder)
    write_json(tmp_path / "memory/day-ads.json", {"items": [{"time": iso(AT), "kind": "regular"}]})
    monkeypatch.setattr(pipeline, "relocate", lambda *a: (AT + timedelta(hours=2), "regular"))
    assert decide(folder, "APPROVE_TEXT") == 0 and not calls
    assert draft_fingerprint(folder) != old
    assert decide(folder, "APPROVE_TEXT", review=old[:12]) == 1
    assert decide(folder, "APPROVE_TEXT") == 0 and len(calls) == 1


def test_original_replacement_skips_prompt_and_model(tmp_path, calls, monkeypatch):
    folder = news(tmp_path)
    draft(folder)
    assert decide(folder, "APPROVE_TEXT") == 0
    assert decide(folder, "REJECT", "--issue", "ошибка на обложке") == 0
    reset_slot(folder, monkeypatch)
    news(tmp_path, 2)
    draft(folder)
    monkeypatch.setattr(compose_photo, "build_prompt", lambda *a, **kw: pytest.fail("unexpected prompt"))
    monkeypatch.setattr(compose_photo, "render_card", lambda *a, **kw: pytest.fail("unexpected render"))
    assert decide(folder, "APPROVE_TEXT") == 0
    assert read_json(folder / "design.json")["fallback_reason"] == "slot_budget"
    assert len(calls) == 1


def test_real_approval_is_bound_to_channel_slot_and_current_files(tmp_path, calls, monkeypatch):
    from newsagent import checks
    monkeypatch.setattr(checks, "repo_root", lambda: tmp_path)
    folder = news(tmp_path)
    context = {"profile": "football", "run_id": folder.name, "publish_allow": True}
    write_json(folder / "context.json", context)
    draft(folder)
    assert not checks.approved_cover_run(folder)
    write_json(folder / "text-approval.json", {"review_hash": draft_fingerprint(folder)})
    assert checks.approved_cover_run(folder)
    with flux.publication_render(folder):
        assert flux._approved.get()
        with flux.publication_render(tmp_path):
            assert not flux._approved.get()
        assert flux._approved.get()
    assert not flux._approved.get()
    for path, data in (
        ("context", {**context, "publish_allow": False}), ("context", {**context, "profile": "hockey"}),
        ("context", {**context, "run_id": "different"}), ("critic", {"verdict": "REJECT"}),
        ("machine", {"status": "FAIL", "phase": "draft"}), ("machine", {"status": "PASS"}),
        ("cover-stop", {"status": "slot_busy"}), ("publish-result", {"status": "scheduled"}),
        ("story", {"title": TITLE}), ("copy", {"title": "Смена тренера"}),
        ("slot-plan", {"publish_at": iso(AT + timedelta(minutes=1))}),
    ):
        file = folder / (path + ".json")
        previous = file.read_bytes() if file.exists() else None
        write_json(file, data)
        assert not checks.approved_cover_run(folder), path
        if previous is None:
            file.unlink()
        else:
            file.write_bytes(previous)
    assert checks.approved_cover_run(folder) and not calls


def test_publication_for_run_trusts_live_context_without_env(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "repo_root", lambda: tmp_path)
    monkeypatch.delenv("PUBLISH_ALLOW", raising=False)
    folder = news(tmp_path)
    write_json(folder / "context.json", {"profile": "football", "run_id": folder.name, "publish_allow": True})
    assert runtime.publication_for_run(folder) is True
    assert runtime.publication_allowed() is False


def test_publication_for_run_blocks_dry_run_opened_under_live_env(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "repo_root", lambda: tmp_path)
    monkeypatch.setenv("PUBLISH_ALLOW", "yes")
    folder = news(tmp_path)
    write_json(folder / "context.json", {"profile": "football", "run_id": folder.name, "publish_allow": False})
    assert runtime.publication_for_run(folder) is None


def test_dry_run_approval_never_spends_or_becomes_live(tmp_path, calls, monkeypatch):
    folder = news(tmp_path)
    write_json(folder / "context.json", {"profile": "football", "run_id": folder.name, "publish_allow": False})
    draft(folder)
    assert decide(folder, "APPROVE_TEXT") == 0
    assert read_json(folder / "design.json")["fallback_reason"] == "dry_run"
    assert "Пробный выпуск" in (folder / "critic-brief.md").read_text()
    assert decide(folder, "PASS") == 0 and publish.publish(folder) == 0
    assert not calls and not (folder / "kie-job.json").exists()
    assert cover_report([folder])[0]["original"] == "dry_run"
    monkeypatch.setenv("PUBLISH_ALLOW", "yes")
    assert publish.publish(folder) == 1


def test_placeholder_fails_machine_before_approval(tmp_path, calls):
    folder = news(tmp_path)
    write_json(folder / "copy.json", {"title": "Заголовок", "paragraphs": []})
    result = pipeline.machine_check(folder, draft=True)
    assert result["status"] == "FAIL" and result["checks"]["title"]["status"] == "FAIL"
    assert not calls


def test_bad_prompt_is_stopped_even_for_valid_draft(tmp_path, calls, monkeypatch):
    folder = news(tmp_path)
    draft(folder)
    monkeypatch.setattr(compose_photo, "build_prompt", lambda *a, **kw: "Рубрика: ТЕМА\nЗаголовок: Заголовок")
    assert decide(folder, "APPROVE_TEXT") == 2
    assert not calls and not (folder / "kie-job.json").exists()
    assert "заголовка" in read_json(folder / "design.json")["flux_error"]


@pytest.mark.parametrize("currency", ["€", "$", "offline", "wrapped"])
def test_player_price_checked_after_one_generation(tmp_path, calls, monkeypatch, currency):
    folder = news(tmp_path)
    title = "Стоимость Христоса Мандаса достигла 20 млн евро"
    story = read_json(folder / "story.json")
    write_json(folder / "story.json", {**story, "title": title, "action": "news", "visual": "infographic"})
    write_json(folder / "copy.json", {"title": title, "paragraphs": []})
    header = ["Христос Мандас", "25 лет"]
    data = {"numbers": ["25", "20 000 000"], "data_complete": True}
    write_json(folder / "photo-kind.json", {
        **data, "kind": "infographic", "subtype": "market", "news_in_image": True, "board_from_source": True,
        "facts": [*header, "Стоимость на Transfermarkt", "€20 000 000", "Позиция", "Вратарь"],
    })

    def verify(path):
        assert path.name == "designed.jpg"
        if currency == "wrapped":
            return {**data, "headline": title, "badge": "СТОИМОСТЬ", "footer": "GOL88.RU",
                    "facts": header + ["Стоимость на Transfermarkt €20 000 000", "Позиция | Вратарь"]}
        if currency == "offline":
            raise compose_photo.GeminiUnavailable("402")
        return {**data, "headline": title, "badge": "СТОИМОСТЬ", "footer": "GOL88.RU",
                "facts": [*header, "Позиция | Вратарь", f"Стоимость на Transfermarkt | {currency}20 000 000"]}

    monkeypatch.setattr(compose_photo, "read_board", verify)
    draft(folder)
    assert not calls
    if currency in {"offline", "wrapped"}:
        assert decide(folder, "APPROVE_TEXT") == 0
        assert "critic-board.json" in (folder / "critic-brief.md").read_text()
        assert (folder / "designed.jpg").exists() and decide(folder, "PASS") == 1
        actual = {**data, "headline": title, "badge": "СТОИМОСТЬ", "footer": "GOL88.RU",
                  "facts": header + ["Стоимость на Transfermarkt | €20 000 000", "Позиция | Вратарь"]}
        write_json(folder / "critic-board.json", {**actual, "numbers": ["25", "30"]})
        assert decide(folder, "PASS") == 1 and publish.publish(folder) == 1
        write_json(folder / "critic-board.json", actual)
        assert decide(folder, "PASS") == 0 and publish.publish(folder) == 0
        verdict = read_json(folder / "critic.json")
        verdict.pop("board")
        write_json(folder / "critic.json", verdict)
        assert not critic_approved(folder)
    elif currency == "€":
        assert decide(folder, "APPROVE_TEXT") == 0
        assert read_json(folder / "design.json")["profile_reordered"]
        assert "поменялись местами" in (folder / "critic-brief.md").read_text()
        assert not critic_approved(folder) and decide(folder, "PASS") == 0
        assert publish.publish(folder) == 0
    else:
        assert decide(folder, "APPROVE_TEXT") == 2
        assert not (folder / "designed.jpg").exists() and publish.publish(folder) == 1
        record_replacement(folder)
        assert "design:" in cover_report([folder])[0]["replaced"][0]["reason"]
    assert len(calls) == 1


def test_competing_vm_cannot_publish_original_or_replace(tmp_path, calls, monkeypatch):
    folder = news(tmp_path)
    draft(folder)

    def busy(*args, **kwargs):
        raise compose_photo.ClaimBlocked("slot_busy")

    monkeypatch.setattr(compose_photo, "render_card", busy)
    assert decide(folder, "APPROVE_TEXT") == 2
    assert read_json(folder / "cover-stop.json") == {"status": "slot_busy"}
    assert cover_report([folder])[0]["stopped_before_render"] == "slot_busy"
    assert not calls and not (folder / "designed.jpg").exists()
    assert publish.publish(folder) == 1


def test_matching_reservation_in_another_vm_never_authorizes_original(tmp_path, calls, monkeypatch):
    folder = news(tmp_path)
    draft(folder)

    def busy(*args, **kwargs):
        raise compose_photo.ClaimBlocked("already_reserved")

    monkeypatch.setattr(compose_photo, "render_card", busy)
    assert decide(folder, "APPROVE_TEXT") == 2
    assert cover_report([folder])[0]["stopped_before_render"] == "already_reserved"
    assert not calls and not (folder / "designed.jpg").exists()
    assert publish.publish(folder) == 1


def test_different_worker_is_not_a_replacement_before_critic_rejects(tmp_path, calls):
    first = news(tmp_path)
    draft(first)
    assert decide(first, "APPROVE_TEXT") == 0
    second = news(tmp_path, 2, reason="ad_other")
    draft(second)
    assert decide(second, "APPROVE_TEXT") == 2
    assert read_json(second / "cover-stop.json")["status"] == "slot_busy"
    assert not (second / "designed.jpg").exists()
    assert len(calls) == 1 and decide(first, "PASS") == 0


@pytest.mark.parametrize("error,expected", [
    ("KIE_API_KEY is empty", "missing_key"), ("Credits insufficient", "credits"),
    ("Invalid API key", "access"), ("upload returned no url", "upload_failed"),
])
def test_reason_for_raw_photo_reaches_release_without_provider_message(tmp_path, calls, monkeypatch, error, expected):
    folder = news(tmp_path)
    draft(folder)

    def unavailable(*args, **kwargs):
        raise flux.FluxUnavailable(error + " private-provider-details")

    monkeypatch.setattr(compose_photo, "render_card", unavailable)
    assert decide(folder, "APPROVE_TEXT") == 0 and not calls
    report, = cover_report([folder])
    assert report["original"] == expected and report["original_for"] == TITLE
    assert "private-provider-details" not in str(report)
    assert not critic_approved(folder)


def test_invalid_wording_and_missing_context_block_kie_before_approval(tmp_path, calls):
    folder = news(tmp_path)
    story = read_json(folder / "story.json")
    for source, misleading in [
        ("Клуб забил 38 голов за первые 16 туров", "Клуб обновил рубеж результативности за 16 туров"),
        ("Клуб забил 38 голов за первые 16 туров", "Клуб установил рекорд лиги — 38 голов"),
        ("Разница в росте двух игроков — 40 сантиметров", "Между двумя игроками 40 см"),
    ]:
        write_json(folder / "story.json", {**story, "title": source, "post_text": source})
        write_json(folder / "copy.json", {"title": misleading, "paragraphs": []})
        result = pipeline.summary(folder, None, None)
        assert "wording" in result["failed_checks"]
        assert pipeline.approve_text(folder, draft_fingerprint(folder)) == 1
    assert not calls and not (folder / "text-approval.json").exists()


def test_caption_ranking_has_one_paid_task_and_independent_review(tmp_path, calls, monkeypatch):
    from newsagent.editing import caption_board, keep_ranking

    folder = news(tmp_path)
    title = "Три самых посещаемых матча сезона прошли в одном городе. Два из них — на одной арене"
    body = title + "\n1) Финал — 50 100 зрителей\n2) Дерби — 44 500 зрителей\n3) Полуфинал — 43 200 зрителей"
    story = {**read_json(folder / "story.json"), "title": title, "post_text": body, "action": "news",
             "visual": "infographic"}
    kind = caption_board(story)
    write_json(folder / "photo-kind.json", kind)
    write_json(folder / "story.json", story)
    write_json(folder / "copy.json", keep_ranking(body))
    draft(folder)
    assert not calls
    expected = title.split(". ")[0]
    assert "Данные взяты из подписи" in (folder / "critic-brief.md").read_text()
    monkeypatch.setattr(compose_photo, "read_board", lambda path: {
        **kind, "headline": expected, "badge": "РЕЙТИНГ", "footer": "GOL88.RU",
    })
    assert decide(folder, "APPROVE_TEXT") == 0
    assert not critic_approved(folder)
    assert len(calls) == 1
    prompt = calls[0]["input"]["prompt"]
    assert "Заголовок: " + expected + "\n" in prompt and "Два из них" not in prompt
    assert "Два из них" in read_json(folder / "caption.json")["plain"]
    assert "Проверь рамку" not in (folder / "critic-brief.md").read_text()
    assert "Без внешней рамки" in prompt and prompt.splitlines()[-3:] == kind["facts"]
    assert decide(folder, "PASS") == 0
    assert compose_photo.compose(folder) == 0 and len(calls) == 1
    assert critic_approved(folder)
