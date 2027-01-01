#!/usr/bin/env python3
"""Механические этапы выпуска одним вызовом. Модель нужна только критику и при сбоях.

Этапы:
  gate     doctor + start_run + реклама + слот. Холостой запуск удаляет run_dir.
  scout    блокировка слота + новости дня + память.
  produce  текст, подпись и исходник до оплаты. Обложку открывает APPROVE_TEXT критика.
  rework   повтор после REWORK критика: --target fn-copy | fn-design.
  publish  validate --require-critic + publish.
  prepare  слоты из day, которым пора: open_post + scout + produce + авто-rework машинного FAIL.
  release  publish всех слотов с PASS критика + общий finish на пачку.
            Дубль и отказ критика не оставляют минуту пустой: другая новость, до 12 замен.
  replace  сюжет не вышел: он больше не берётся, на ту же минуту готовится другой.
  finish   сводка трудностей, аудит, prune; решает, нужен ли LLM-фиксер.

Каждый этап печатает одну строку JSON. Коды: 0 дальше, 2 штатная остановка, 1 ошибка.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from copy_workflow import prepare_fallback, recover_cursor_fallback, start_revision  # noqa: E402
from newsagent.card_layout import copy_key  # noqa: E402
from newsagent.channel import direction, footer, load as channel_config, moment_hours, voice as voice_config  # noqa: E402
from newsagent.checks import critic_approved, draft_fingerprint, freshness_issue, machine_check, reaction_issue, review_fingerprint, run_matches_profile  # noqa: E402
from newsagent.ads import select_ad_entries  # noqa: E402
from newsagent.ads_watch import adopt_channel, read_state, sync  # noqa: E402
from newsagent.sender import safe_error  # noqa: E402
from newsagent.channels import normalize_messages, read_inbox  # noqa: E402
from newsagent.design_review import extreme_design_issues  # noqa: E402
from newsagent.difficulties import EXPECTED, collect_difficulties, report_difficulty  # noqa: E402
from newsagent.flux import load_model, non_retryable_error  # noqa: E402
from newsagent.kie_jobs import cover_report, record_replacement  # noqa: E402
from newsagent.memory import canonical_url, channel_duplicate, connect, occupied_slots, remember_story, set_slot_status, try_lock_slot  # noqa: E402
from newsagent.replan import conflict, crowded_overwrite, relocate  # noqa: E402
from newsagent.vision import STORY_TYPES  # noqa: E402
from newsagent.telegram_ids import private_id  # noqa: E402
from newsagent.runtime import channel_env, publication_allowed, handoff_path, memory_dir, profile_id, file_lock, iso, load_dotenv, now_msk, parse_iso, read_json, repo_root, write_json  # noqa: E402
from newsagent.schedule import (  # noqa: E402
    BATCH_FROM,
    DAILY_REGULAR_POSTS,
    AUTO_END,
    regular_occupancy,
    batch_slots,
    day_slots,
    next_prepare_at,
    next_publish,
    prepare_wakes,
    recover_late_regulars,
    slots_due,
)
from newsagent.wakes import arm_wakes  # noqa: E402

HANDOFF = handoff_path(ROOT)
DAY_PLAN = memory_dir(ROOT) / "day-plan.json"
COMPACT = False
MAX_AUTO_REWORK = 2
# Слот не остаётся пустым: другая новость, в том числе чуть старше. Дальше лента кончилась.
REPLACEMENT_LIMIT = 12


def run(script: str, *args: str) -> tuple[int, str]:
    budget = {"compose_photo.py": 900, "publish.py": 360, "inspect_photo.py": 420}.get(script, 300)
    env = os.environ.copy()
    if "--run-dir" in args and script in {"pick_story.py", "inspect_photo.py", "compose_photo.py", "write_copy.py", "write_voice.py"}:
        env["TGNEWS_USAGE_DIR"] = str(resolve(args[args.index("--run-dir") + 1]))
        env["TGNEWS_USAGE_ROLE"] = Path(script).stem
    try:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / script), *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=budget,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return 124, f"{script} timeout after {budget}s"
    lines = [line for line in (proc.stdout + proc.stderr).splitlines() if line.strip()]
    return proc.returncode, (lines[-1] if lines else "")


def compact(payload: dict) -> dict:
    """Директору нужны действия и предупреждения. Сетка и полные отчёты остаются на диске."""
    data = dict(payload)
    if profile_id() != "football":
        data["profile"] = profile_id()
    if "timetable" in data:
        data["pending_overwrites"] = sum(row["reason"] != "regular" for row in data.pop("timetable"))
    if data.get("replacements"):
        data["replacements"] = [
            {key: item[key] for key in ("run_dir", "status", "publish_at") if key in item}
            for item in data["replacements"]
        ]
        data["posts"] = [row for row in data.get("posts", []) if row["status"] != "replaced"]
    if data.get("fixer") == "skip":
        data.pop("brief", None)
    if data.get("machine") == "PASS":
        for key in ("copy", "photo_review", "design_engine"):
            data.pop(key, None)
    return data


def emit(payload: dict, code: int) -> int:
    print(json.dumps(compact(payload) if COMPACT else payload, ensure_ascii=False, separators=(",", ":")))
    return code


def note(block: str, lines: list[str]) -> None:
    if HANDOFF.exists():
        with HANDOFF.open("a", encoding="utf-8") as handle:
            handle.write(f"\n=== {block} ===\n" + "\n".join(lines) + "\n")


def _gemini_down_problems(problems: list[str]) -> bool:
    if not problems:
        return False
    needles = ("GeminiUnavailable", "gemini_unavailable", "Gemini не написал")
    return all(any(marker in item for marker in needles) for item in problems)


def report(
    run_dir: Path,
    role: str,
    problems: list[str],
    recovered: str = "",
    fix: str = "",
    files: str = "",
    kind: str = "",
) -> None:
    """kind — штатная ситуация (нет новости, дубль, REWORK, внешний API): фиксера она не будит."""
    context = run_dir / "context.json"
    run_id = read_json(context)["run_id"] if context.exists() else run_dir.name
    report_difficulty(
        run_dir,
        role=role,
        run_id=run_id,
        status="difficulty" if problems else "none",
        severity=("low" if kind else "medium") if problems else "low",
        category=EXPECTED if kind else "other",
        summary="; ".join(problems),
        recovered=recovered,
        fix=fix,
        files=[item for item in files.split(",") if item],
        kind=kind,
    )


def resolve(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else repo_root() / path


_CURSOR_COPY_FILES = frozenset({"source-board.json", "copy.json", "voice.json"})


def _cursor_miss_gemini_down(run_dir: Path, missing: list[str]) -> bool:
    """Промах Cursor после недоступности Gemini — штатный expected, не инцидент."""
    if not missing or set(missing) - _CURSOR_COPY_FILES:
        return False
    kind_path = run_dir / "photo-kind.json"
    kind = read_json(kind_path) if kind_path.is_file() else {}
    cursor_attempted = (run_dir / "fallback-attempts.json").is_file()
    if kind.get("gemini_vision_down") and "source-board.json" in missing:
        return True
    copy_path = run_dir / "copy.json"
    if "copy.json" in missing:
        if not copy_path.is_file():
            return cursor_attempted
        if read_json(copy_path).get("_stub"):
            return True
    voice_path = run_dir / "voice.json"
    if "voice.json" in missing and not voice_path.is_file():
        return cursor_attempted
    if voice_path.is_file():
        voice = read_json(voice_path)
        if voice.get("_stub") or voice.get("reason") == "gemini_unavailable":
            return True
    return bool(
        "source-board.json" in missing
        and kind.get("needs_source_board")
        and kind.get("engine") == "heuristic"
    )


def _report_cursor_miss(run_dir: Path, missing: list[str], *, recovered: bool) -> None:
    msg = ["Cursor дважды не заполнил " + ", ".join(missing)]
    if recovered:
        report(
            run_dir,
            "fn-copy",
            msg,
            recovered="story_fallback и правила голоса",
            files="scripts/copy_workflow.py",
            kind="cursor_fallback",
        )
        return
    if _cursor_miss_gemini_down(run_dir, missing):
        report(
            run_dir,
            "fn-copy",
            msg,
            recovered="Gemini недоступен, резерв Cursor не заполнил файлы",
            kind="gemini_down",
        )
        return
    report(run_dir, "fn-copy", msg, files="agents/fn-copy.md,scripts/copy_workflow.py")


def _cursor_copy_pending(run_dir: Path) -> tuple[str | None, list[str]]:
    """Одна полная попытка Cursor, затем story_fallback. Частичное заполнение даёт ещё один needs_llm_copy."""
    missing = prepare_fallback(run_dir)
    if not missing:
        (run_dir / "fallback-attempts.json").unlink(missing_ok=True)
        return None, []
    attempts = run_dir / "fallback-attempts.json"
    if not attempts.exists():
        write_json(attempts, {"missing": missing})
        return "needs_llm_copy", missing
    recorded = read_json(attempts)
    prev = set(recorded.get("missing") or [])
    current = set(missing)
    if current - prev:
        write_json(attempts, {"missing": missing})
        return "needs_llm_copy", missing
    if current and current < prev:
        write_json(attempts, {"missing": missing, "partial": True})
        return "needs_llm_copy", missing
    if recover_cursor_fallback(run_dir):
        attempts.unlink(missing_ok=True)
        (run_dir / "copy-brief.md").unlink(missing_ok=True)
        return "recovered", missing
    (run_dir / "copy-brief.md").unlink(missing_ok=True)
    (run_dir / "critic.json").unlink(missing_ok=True)
    write_json(run_dir / "machine.json", {"status": "FAIL", "checks": {}})
    return "machine_fail", missing


def _fallback_ads() -> list[dict]:
    """Канал рекламы не прочитался: последний известный список + текст, пришедший вебхуком."""
    return select_ad_entries(normalize_messages(read_inbox()), initial=read_state().get("items"), keep_source=True)


def _move_blocked(ads: list, reader: str) -> list[dict]:
    """Готовый пост из паузы переезжает той же отложкой на свободную минуту. Текст и карточка те же."""
    result = sync(ads, reader=reader, force=True)
    return [
        {key: move.get(key) for key in ("from", "to", "status", "why", "detail", "run_id") if move.get(key)}
        for move in result["moves"]
    ]


def stage_day(args) -> int:
    """Расписание дня и только те посты, которые пора заготавливать сейчас."""
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "doctor.py")], cwd=str(ROOT), capture_output=True, text=True
    )
    if proc.returncode != 0:
        bad = [line for line in proc.stdout.splitlines() if line.startswith(("ERROR", "WARN"))]
        return emit({"stage": args.stage, "status": "doctor_error", "issues": bad}, 1)
    batch_id = secrets.token_hex(6)
    code, out = run("start_run.py", "--run-id", f"dayplan-{batch_id}")
    run_dir_rel = out.split("=", 1)[1] if out.startswith("run_dir=") else ""
    if code != 0 or not run_dir_rel:
        return emit({"stage": args.stage, "status": "start_error", "detail": out}, 1)
    run_dir = resolve(run_dir_rel)
    code, out = run("fetch_ads.py", "--run-dir", run_dir_rel)
    ads_payload = read_json(run_dir / "ads.json") if (run_dir / "ads.json").exists() else {}
    warning = ""
    if code != 0 or ads_payload.get("status") != "ok":
        if publication_allowed() and private_id(channel_env("ADS_CHANNEL")):
            shutil.rmtree(run_dir, ignore_errors=True)
            return emit({"stage": args.stage, "status": "ads_unavailable",
                         "detail": "Закрытое расписание недоступно. Выпуск и переносы остановлены."}, 1)
        warning = f"канал рекламы не прочитан ({out}); взят последний известный список и текст из вебхука"
        items = _fallback_ads()
        ads_payload = {"status": "ok", "reader": "fallback", "stale": True, "items": items, "slots": [item["time"] for item in items]}
    write_json(memory_dir(repo_root()) / "day-ads.json", ads_payload)
    ads = ads_payload.get("items") or []
    shutil.rmtree(run_dir, ignore_errors=True)
    conn = connect(memory_dir(repo_root()) / "news.db")
    channel_warning = ""
    try:
        adopted = adopt_channel()
        if adopted.get("status") != "ok":
            channel_warning = f"отложка канала не сверена: {adopted.get('why')}"
    except Exception as exc:  # noqa: BLE001
        channel_warning = f"отложка канала не прочитана: {safe_error(exc)}"
    if channel_warning and publication_allowed() and private_id(channel_env("NEWS_CHANNEL_ID")):
        return emit({"stage": args.stage, "status": "channel_unavailable",
                     "detail": "Не удалось проверить отложку закрытого канала."}, 1)
    moved = _move_blocked(ads, ads_payload.get("reader") or "")
    alerts = [move for move in moved if move.get("status") != "moved"]
    now = now_msk()
    occupied = occupied_slots(conn)
    pending, missed = recover_late_regulars(now, batch_slots(now, ads, occupied), ads, occupied)
    due = slots_due(now, pending, ads)

    def pack(items: list[dict]) -> list[dict]:
        return [{"publish_at": iso(item["publish_at"]), "reason": item["reason"]} for item in items]

    timetable = pack(pending)
    slots = pack(due)
    extra = {"moved": moved, "timetable": timetable}
    if missed:
        extra["missed_regulars"] = [iso(moment) for moment in missed]
    wake = next_prepare_at(now, pending, ads)
    if wake is not None:
        extra["next_prepare_at"] = iso(wake)
    try:
        armed = arm_wakes(prepare_wakes(now, pending, ads))
    except Exception as exc:  # noqa: BLE001
        armed = {"scheduler": "failed", "detail": safe_error(exc)}
    extra["scheduler"] = armed.get("scheduler")
    if armed.get("wakes"):
        extra["wakes"] = armed["wakes"]
    if armed.get("detail"):
        extra["scheduler_detail"] = armed["detail"]
    if armed.get("failed"):
        extra["wake_errors"] = armed["failed"]
    if alerts:
        extra["move_alerts"] = alerts
    if warning:
        extra["ads_warning"] = warning
    if channel_warning:
        extra["channel_warning"] = channel_warning
    upcoming = [item["time"] for item in ads if parse_iso(item["time"]) >= now - timedelta(hours=2)]
    if upcoming:
        extra["ads"] = upcoming
    if now.timetz().replace(tzinfo=None) >= BATCH_FROM:
        planned = day_slots(now.date(), ads)
        extra["regulars"] = sum(1 for _moment, reason in planned if reason == "regular")
        extra["overwrites"] = sum(1 for _moment, reason in planned if reason != "regular")
        if AUTO_END is not None:
            existing = regular_occupancy(now.date(), ads, occupied)
            extra["regulars_done_or_reserved"] = len(existing)
            extra["regulars"] = len(existing) + sum(row["reason"] == "regular" for row in pending)
        if extra["regulars"] < DAILY_REGULAR_POSTS:
            extra["grid_warning"] = f"обычных постов {extra['regulars']} из {DAILY_REGULAR_POSTS}"
    day = {"date": now.date().isoformat(), "timetable": timetable, "slots": slots, "prepared": []}
    if slots and COMPACT:
        # Каждый wake/webhook продолжает собственную пачку даже после следующего day.
        extra["batch_id"] = batch_id
        day["created_at"] = iso(now)
        write_json(_batch_path(batch_id), day)
    if not COMPACT:
        if not slots:
            day["prepared"] = _read_plan().get("prepared") or []
        write_json(DAY_PLAN, day)
    if not slots:
        plan = pending[0] if pending else next_publish(now, ads, occupied | set(missed)) or {}
        return emit(
            {
                "stage": args.stage,
                "status": "idle",
                "next_publish_at": iso(plan["publish_at"]) if plan.get("publish_at") else None,
                "reason": plan.get("reason"),
                **extra,
            },
            2,
        )
    return emit(
        {"stage": args.stage, "status": "batch", "slots": slots, "count": len(slots), **extra},
        0,
    )


def stage_gate(args) -> int:
    return stage_day(args)


def stage_scout(args) -> int:
    payload, code = scout_run(args.run_dir)
    return emit(payload, code)


def scout_run(run_dir_rel: str) -> tuple[dict, int]:
    run_dir = resolve(run_dir_rel)
    code, out = run("lock_slot.py", "--run-dir", run_dir_rel)
    if code == 3:
        report(run_dir, "fn-scout", [])
        return {"stage": "scout", "status": "slot_busy"}, 2
    if code != 0:
        report(run_dir, "fn-scout", [f"резерв минуты недоступен: {out}"], files="scripts/lock_slot.py")
        return {"stage": "scout", "status": "lock_error"}, 1
    code, out = run("fetch_news.py", "--run-dir", run_dir_rel)
    problems = [] if code == 0 else [f"ленты недоступны: {out}"]
    code, out = run("pick_story.py", "--run-dir", run_dir_rel)
    if code != 0:
        run("lock_slot.py", "--run-dir", run_dir_rel, "--status", "skipped")
        report(
            run_dir, "fn-scout", problems + ["нет неопубликованной новости за день"], recovered="слот skipped", kind="no_news"
        )
        return {"stage": "scout", "status": "no_news"}, 2
    story = read_json(run_dir / "story.json")
    report(run_dir, "fn-scout", problems, recovered="часть лент пропущена" if problems else "", kind="feeds_down")
    note("FN-SCOUT", [f"story: {story.get('title')}", f"url: {story.get('url')}"])
    return {
        "stage": "scout",
        "status": "ok",
        "title": story.get("title"),
        "clubs": story.get("clubs") or [],
        "action": story.get("action"),
    }, 0


def _write_copy(run_dir_rel: str) -> dict:
    code, out = run("write_copy.py", "--run-dir", run_dir_rel)
    if code == 3:
        return {"needs_llm_copy": True, "problems": [f"Gemini не написал текст: {out}"]}
    return {"problems": [f"write_copy: {out}"] if code else []}


def _finish_copy(run_dir_rel: str, *, voice_only: bool = False) -> dict:
    # validate_post рендерит окончательную подпись и проверяет лимит UTF-16.
    steps = ["write_voice.py"]
    if not voice_only or not (resolve(run_dir_rel) / "emoji.json").exists():
        steps.insert(0, "place_emoji.py")
    for script in steps:
        code, out = run(script, "--run-dir", run_dir_rel)
        if script == "write_voice.py" and code == 3:
            return {"needs_llm_copy": True, "problems": [f"Gemini не написал голос: {out}"]}
        if code:
            return {"problems": [f"{script}: {out}"]}
    return {"problems": []}


def copy_chain(run_dir_rel: str) -> dict:
    copy = _write_copy(run_dir_rel)
    return copy if copy["problems"] else _finish_copy(run_dir_rel)


def _prepare_photo(run_dir_rel: str) -> dict:
    result: dict = {"problems": [], "notes": []}
    for script in ("fetch_photo.py", "inspect_photo.py"):
        code, out = run(script, "--run-dir", run_dir_rel)
        if code:
            result["problems"].append(f"{script}: {out}")
            return result
    if "visual=infographic" in out:
        result["notes"].append("инфографика с построчной сверкой")
    if "engine=heuristic translate" in out:
        result["notes"].append("Gemini Vision недоступен, тип картинки определён эвристикой")
    return result


def design_chain(run_dir_rel: str, prepared: dict | None = None) -> dict:
    result = prepared or _prepare_photo(run_dir_rel)
    if result["problems"]:
        return result
    run_dir = resolve(run_dir_rel)
    for script in ("compose_photo.py", "review_photo.py"):
        code, out = run(script, "--run-dir", run_dir_rel)
        if code:
            result["problems"].append(f"{script}: {out}")
            return result
    design = read_json(run_dir / "design.json")
    if design.get("fallback") == "source":
        note = {
            "slot_budget": "Лимит минуты, на проверку передан исходник замены",
            "dry_run": "Пробный выпуск без обращения к Kie, на проверку передан исходник",
        }.get(design.get("fallback_reason"), "Kie недоступна, на проверку передан исходник без обработки")
        result["notes"].append(note)
    result["engine"] = design.get("engine")
    result["review"] = out.split("=", 1)[-1] if out else ""
    return result


def summary(run_dir: Path, copy: dict | None, design: dict | None) -> dict:
    payload: dict = {"stage": "produce"}
    if copy is not None:
        payload["copy"] = "needs_llm" if copy.get("needs_llm_copy") else ("ok" if not copy["problems"] else "issues")
    problems = (copy or {}).get("problems", []) + (design or {}).get("problems", [])
    if design is None and not problems and (run_dir / "design.json").is_file() and (run_dir / "copy.json").is_file():
        card = read_json(run_dir / "design.json")
        if (card.get("render_mode") == "full_ai" or card.get("layout_version")) and card.get("copy_key") != copy_key(read_json(run_dir / "copy.json")):
            for script, flags in (("compose_photo.py", ["--refresh-text"]), ("review_photo.py", [])):
                code, out = run(script, "--run-dir", str(run_dir), *flags)
                if code:
                    problems.append(f"{script}: {out}")
                    break
    if problems:
        payload["problems"] = problems
    if design is not None:
        payload["design_engine"] = design.get("engine")
        payload["photo_review"] = design.get("review")
        if design.get("notes"):
            payload["notes"] = design["notes"]
    (run_dir / "machine.json").unlink(missing_ok=True)
    draft = design is None and not (run_dir / "design.json").exists()
    if draft:
        payload["phase"] = "draft"
    code, out = run("validate_post.py", "--run-dir", str(run_dir), *(["--draft"] if draft else []))
    machine = read_json(run_dir / "machine.json") if (run_dir / "machine.json").exists() else {}
    failed = {name: item.get("detail", "") for name, item in (machine.get("checks") or {}).items() if item.get("status") != "PASS"}
    payload["machine"] = machine.get("status", "missing")
    if failed:
        payload["failed_checks"] = failed
    if (code or problems) and payload["machine"] in {"PASS", "missing"}:
        payload["machine"] = "FAIL"
        payload["problems"] = problems or [f"validate_post: {out}"]
        write_json(run_dir / "machine.json", {"status": "FAIL", "checks": {"prepare": {"status": "FAIL", "detail": payload["problems"][0]}}})
    if payload["machine"] == "PASS":
        write_critic_brief(run_dir)
    return payload


def machine_issues(run_dir: Path) -> list[str]:
    machine = read_json(run_dir / "machine.json") if (run_dir / "machine.json").exists() else {}
    return [
        f"{name}: {item.get('detail', '')}"
        for name, item in (machine.get("checks") or {}).items()
        if item.get("status") != "PASS"
    ]


def _slot_age_line(story: dict, run_dir: Path) -> str:
    """Возраст источника к минуте слота: по нему критик решает, жив ли ещё итог матча."""
    plan = read_json(run_dir / "slot-plan.json") if (run_dir / "slot-plan.json").exists() else {}
    published = parse_iso(story["published_at"]) if story.get("published_at") else None
    slot_at = parse_iso(plan["publish_at"]) if plan.get("publish_at") else None
    threshold = moment_hours()
    limit = f"Порог итога матча: {threshold:g} ч."
    if published is None or slot_at is None:
        return f"Возраст источника к минуте слота: неизвестен. {limit} Итог матча — REJECT."
    seconds = (slot_at - published).total_seconds()
    in_window = 0 <= seconds <= threshold * 3600
    label = "в пределах окна" if in_window else "вне окна, итог матча — REJECT"
    return f"Возраст источника к минуте слота: {seconds:g} с ({label}). {limit}"


def write_critic_brief(run_dir: Path) -> Path:
    """Всё, что нужно критику, одним коротким файлом: без id custom emoji и служебных полей."""
    story = read_json(run_dir / "story.json")
    copy = read_json(run_dir / "copy.json")
    caption = read_json(run_dir / "caption.json") if (run_dir / "caption.json").exists() else {}
    emoji = read_json(run_dir / "emoji.json") if (run_dir / "emoji.json").exists() else {}
    design = read_json(run_dir / "design.json") if (run_dir / "design.json").exists() else {}
    raw_title_emoji = emoji.get("title_emoji") or []
    if isinstance(raw_title_emoji, dict):
        title_emojis = [raw_title_emoji]
    elif isinstance(raw_title_emoji, list):
        title_emojis = [item for item in raw_title_emoji if isinstance(item, dict)]
    else:
        title_emojis = []
    crests = [
        ",".join(item.get("tags") or []) or item.get("fallback") or "?" for item in title_emojis
    ]
    source = str(copy.get("source_text") or "").strip()
    kind = read_json(run_dir / "photo-kind.json") if (run_dir / "photo-kind.json").exists() else {}
    facts = kind.get("facts") or (story.get("image_facts") or {}).get("facts") or []
    numbers = kind.get("numbers") or design.get("numbers_before") or []
    root = run_dir.relative_to(repo_root()) if run_dir.is_relative_to(repo_root()) else run_dir
    draft = not (run_dir / "design.json").exists()
    image = root / str(read_json(run_dir / "photo.json")["file"] if draft else design.get("file") or "designed.jpg")
    try:
        version = (draft_fingerprint(run_dir) if draft else review_fingerprint(run_dir))[:12]
    except (OSError, KeyError, ValueError):
        version = "неполный комплект"
    lines = [
        f"# Проверка --review {version}",
        "Решение: сначала смысл. Без самого события — «из поста неясно, что случилось». Итог матча решай по смыслу.",
        _slot_age_line(story, run_dir),
    ]
    if draft:
        lines.append(f"ЧЕРНОВИК. Исходник `{image}`. Проверь новость и фото до оплаты. "
                     "Если всё верно, APPROVE_TEXT, затем проверь готовую обложку по новому брифу.")
        lines.append("Прочитай надписи на всех кадрах, даже на обычном фото. Если важная подпись потеряна, "
                     "не одобряй. Сверь, что время публикации не выдано за время съёмки.")
        lines.append("Сравни с исходником. Понятны действие, причина реакции, величина и период? "
                     "Верни потерянный смысл и естественные слова. Для рекорда проверь основание и масштаб. "
                     "В рейтинге сверь каждое место, участников и числа. Исправимое — REWORK fn-copy до оплаты.")
    else:
        lines.append(f"ФИНАЛ. Картинка `{image}`. Подпись канала {footer()}.")
    if channel_config().get("crests", True):
        lines.append(f"Гербы: {', '.join(crests) or 'нет'}. Клубы сюжета: {', '.join(story.get('clubs') or []) or '?'}")
    if direction():
        voice_mode = voice_config().get("mode", "fan")
        icon = "гербы клубов" if channel_config().get("crests") else channel_config()["icon"]
        tone = voice_config().get("tone", "") if voice_mode != "off" else ""
        lines.insert(1, f"{direction()} Заголовок — {icon}. Реплика — {voice_mode}. {tone}")
    elif voice_config().get("tone") and (run_dir / "voice.json").exists() and read_json(run_dir / "voice.json").get("comment"):
        lines.append("Тон реплики — " + voice_config()["tone"])
    if kind.get("subtype") in STORY_TYPES:
        lines.append("Сверь отдельно каждого героя, его действие, подпись и последовательность кадров. "
                     "Соседство снимков не доказывает ответ, намерение или эмоцию. Не теряй контраст сцен.")
    if design.get("fallback") == "source":
        if design.get("fallback_reason") == "slot_budget":
            lines.append("Лимит минуты исчерпан. Для замены проверь её оригинал без обработки, включая все строки таблицы.")
        elif design.get("fallback_reason") == "dry_run":
            lines.append("Пробный выпуск без Kie. Проверь оригинал без обработки.")
        else:
            lines.append(f"Kie недоступна ({design.get('fallback_reason') or 'unavailable'}). В посте исходное фото без обработки.")
    elif design.get("source_file"):
        if design.get("board_review") == "critic":
            reason = "OCR по-разному разделил строки." if design.get("board_reason") == "line_breaks" else "Vision недоступен."
            lines.append(reason + " До PASS прочитай финальный JPEG и запиши в папке выпуска critic-board.json "
                         "с полями facts (массив строк, ячейки через |), numbers (массив строк по порядку без чисел "
                         "из оформления), badge, headline, footer (строки), data_complete (true). Не копируй эталон. "
                         "При нечитаемых данных или расхождении REWORK fn-design.")
        if design.get("profile_reordered"):
            lines.append("На карточке игрока поменялись местами блоки позиции и стоимости. Сверь имя, возраст, "
                         "обе подписи с их значениями и валюту по оригиналу. Любая ошибка или сомнение — брак.")
        lines.append(f"Оригинал для сверки: `{root / design['source_file']}`")
        lines.append(f"Бейдж «{design.get('badge')}», заголовок «{design.get('headline')}».")
        if design.get("render_mode") == "full_ai":
            if design.get("detail"):
                lines.append("Выноска дословно — " + design["detail"])
            lines.append("Сверь каждую букву и цифру на изображении. Все заданные надписи по одному разу, без добавлений. "
                         "Проверь статус события и читаемость в превью. Брак — «ошибка на обложке».")
            if design.get("template") != "infographic":
                lines.append("Проверь рамку, лицо и жесты.")
        elif design.get("layout_version"):
            lines.append("Сверь статус события, одну рубрику и подпись. Проверь края рамки, лица, жесты и последнюю строку.")
    if story.get("visual") == "infographic" or design.get("template") == "infographic":
        lines.append(f"Инфографика {kind.get('subtype') or ''}. Свободная композиция, рамка не требуется. Сверь все строки.")
        if kind.get("board_origin") == "caption":
            lines.append("Данные взяты из подписи источника, фото служит фоном. Сверь места, пары, даты и значения с подписью.")
        elif kind.get("board_origin") == "cursor":
            lines.append("Расшифровка fn-copy. Самостоятельно сверь с картинкой все строки, порядок и тип события до оплаты.")
    row_numbers = re.findall(r"\d+", " ".join(map(str, facts)))
    if numbers and row_numbers != re.findall(r"\d+", " ".join(map(str, numbers))):
        lines.append("Цифры источника: " + ", ".join(map(str, numbers)))
    if facts:
        lines.extend(["Факты картинки:", *map(str, facts)])
    if copy.get("bold_spans"):
        lines.append("Жирным: " + " / ".join(copy["bold_spans"]))
    feedback = run_dir / "rework.json"
    if feedback.exists():
        lines.append("Проверь правки: " + " / ".join(read_json(feedback).get("issues") or []))
    lines += ["## Готовый пост", str(caption.get("plain") or (run_dir / "caption.html").read_text(encoding="utf-8")).strip(),
              "## Источник " + str(story.get("published_at") or "")]
    for field in ("title", "summary"):
        value = str(story.get(field) or "").strip()
        if value and value not in source:
            lines.append(value)
    lines += [source, ""]
    path = run_dir / "critic-brief.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def reject_empty_reaction(run_dir: Path, payload: dict) -> bool:
    if "reaction" not in (payload.get("failed_checks") or {}):
        return False
    story_path = run_dir / "story.json"
    if story_path.exists():
        story = read_json(story_path)
        if story.get("url"):
            remember_story(connect(memory_dir(repo_root()) / "news.db"), story, "rejected")
    payload["status"] = "rejected"
    detail = str(payload["failed_checks"]["reaction"])
    payload["reason"] = "statement_without_content" if detail.startswith("заявление") else "reaction_without_words"
    return True


def _before_design(run_dir: Path, posts: list[dict]) -> dict | None:
    """Окончательный отказ по сути новости проверяем до платной обложки и реплики."""
    copy = read_json(run_dir / "copy.json")
    if posts:
        publish_at = parse_iso(read_json(run_dir / "slot-plan.json")["publish_at"])
        plain = "\n".join([copy.get("title") or "", *(copy.get("paragraphs") or [])])
        for post in posts:
            reason = channel_duplicate(plain, post, publish_at)
            if reason:
                check = {"status": "FAIL", "detail": reason}
                write_json(run_dir / "machine.json", {"status": "FAIL", "checks": {"duplicate": check}})
                return {"stage": "produce", "status": "rejected", "machine": "FAIL",
                        "reason": "channel_duplicate", "failed_checks": {"duplicate": reason}}
    issue = reaction_issue(copy)
    if not issue:
        return None
    payload = {"stage": "produce", "machine": "FAIL", "failed_checks": {"reaction": issue}}
    write_json(run_dir / "machine.json", {"status": "FAIL", "checks": {"reaction": {"status": "FAIL", "detail": issue}}})
    reject_empty_reaction(run_dir, payload)
    return payload


def _channel_snapshot() -> tuple[set[datetime], list[dict]]:
    """Одним чтением Telegram проверяем и минуту, и повторы в других слотах."""
    try:
        posts = adopt_channel(include_posts=True).get("posts", [])
    except Exception:
        posts = []
    conn = connect(memory_dir(repo_root()) / "news.db")
    taken: set[datetime] = set()
    for row in conn.execute("SELECT publish_at FROM slots WHERE status IN ('scheduled', 'queued', 'sent', 'delivery_unknown')"):
        taken.add(parse_iso(row["publish_at"]).replace(microsecond=0))
    return taken, posts


def produce_run(run_dir_rel: str) -> tuple[dict, int]:
    run_dir = resolve(run_dir_rel)
    if not run_matches_profile(run_dir):
        return {"stage": "produce", "status": "refused", "detail": "выпуск другого канала"}, 1
    plan_path = run_dir / "slot-plan.json"
    slot_key = str(read_json(plan_path).get("publish_at") or "") if plan_path.exists() else ""
    taken, posts = _channel_snapshot() if slot_key else (set(), [])
    if slot_key and parse_iso(slot_key).replace(microsecond=0) in taken:
        return {"stage": "produce", "status": "slot_busy", "detail": "на эту минуту в канале уже есть пост"}, 2
    if (run_dir / "copy-brief.md").exists() or (run_dir / "fallback-attempts.json").exists():
        copy_status, missing = _cursor_copy_pending(run_dir)
        if copy_status == "needs_llm_copy":
            return {"stage": "produce", "status": "needs_llm_copy", "missing": missing}, 3
        if copy_status == "machine_fail":
            _report_cursor_miss(run_dir, missing, recovered=False)
            return {"stage": "produce", "status": "machine_fail", "missing": missing}, 1
        if copy_status == "recovered":
            _report_cursor_miss(run_dir, missing, recovered=True)
    if critic_approved(run_dir):
        # Валидатор повторно проверит свежесть и текущее состояние, без генераций.
        payload = summary(run_dir, None, None)
        if payload["machine"] == "PASS":
            payload["status"] = "approved" if critic_approved(run_dir) else "ok"
            return payload, 0
        return {**payload, "status": "machine_fail"}, 1
    load_model(run_dir, slot_key or run_dir.name)
    # Завершаем текст, реплику и сверку исходника до обращения к Kie.
    design = _prepare_photo(run_dir_rel)
    if not design["problems"] and slot_key:
        # Состав или итог иногда виден только на картинке. Не тратим запросы на заведомо старую новость.
        stale = freshness_issue(read_json(run_dir / "story.json"), parse_iso(slot_key))
        if stale:
            write_json(run_dir / "machine.json", {"status": "FAIL", "checks": {"stale": {"status": "FAIL", "detail": stale}}})
            return {"stage": "produce", "status": "rejected", "reason": stale, "machine": "FAIL"}, 2
    kind_path = run_dir / "photo-kind.json"
    if not design["problems"] and kind_path.is_file() and read_json(kind_path).get("needs_source_board"):
        copy_status, missing = _cursor_copy_pending(run_dir)
        if copy_status == "needs_llm_copy":
            return {"stage": "produce", "status": "needs_llm_copy", "missing": missing}, 3
        if copy_status == "machine_fail":
            _report_cursor_miss(run_dir, missing, recovered=False)
            return {"stage": "produce", "status": "machine_fail", "missing": missing}, 1
        if copy_status == "recovered":
            _report_cursor_miss(run_dir, missing, recovered=True)
    copy = {"problems": []} if design["problems"] else _write_copy(run_dir_rel)
    if not design["problems"] and not copy["problems"]:
        rejected = _before_design(run_dir, posts)
        if rejected:
            return rejected, 2
        copy = _finish_copy(run_dir_rel)
    gemini_only = bool(copy["problems"]) and all(item.startswith("Gemini") for item in copy["problems"])
    report(
        run_dir,
        "fn-copy",
        copy["problems"],
        recovered="см. produce",
        files="scripts/write_copy.py",
        kind="gemini_down" if gemini_only else "",
    )
    design_gemini = _gemini_down_problems(design["problems"])
    report(
        run_dir,
        "fn-design",
        design["problems"],
        recovered="; ".join(design["notes"]),
        files="scripts/compose_photo.py",
        kind="gemini_down" if design_gemini else "",
    )
    if copy.get("needs_llm_copy"):
        (run_dir / "machine.json").unlink(missing_ok=True)
        copy_status, missing = _cursor_copy_pending(run_dir)
        if copy_status == "needs_llm_copy":
            return {"stage": "produce", "status": "needs_llm_copy", "missing": missing}, 3
        if copy_status == "machine_fail":
            _report_cursor_miss(run_dir, missing, recovered=False)
            return {"stage": "produce", "status": "machine_fail", "missing": missing}, 1
        if copy_status == "recovered":
            _report_cursor_miss(run_dir, missing, recovered=True)
            copy = _finish_copy(run_dir_rel)
    payload = summary(run_dir, copy, design if design["problems"] else None)
    if reject_empty_reaction(run_dir, payload):
        note("PRODUCE", ["rejected: нет слов первой стороны"])
        return payload, 2
    payload["status"] = "ok" if payload["machine"] == "PASS" else "machine_fail"
    note("PRODUCE", [f"copy: {payload.get('copy')}", f"design: {payload.get('design_engine')}", f"machine: {payload['machine']}"])
    return payload, 0 if payload["machine"] == "PASS" else 1


def approve_text(run_dir: Path, version: str) -> int:
    """Только из critic_verdict под блокировкой. Разрешает картинку, но не публикацию."""
    from publish import cover_blocker, latest_ads

    draft = machine_check(run_dir, draft=True)
    if (draft["status"] != "PASS" or draft["caption"] != read_json(run_dir / "caption.json")
            or draft_fingerprint(run_dir) != version):
        print("REFUSE черновик изменился, нужна повторная проверка")
        return 1
    stop = run_dir / "cover-stop.json"
    blocker = cover_blocker(run_dir, draft["caption"]["plain"])
    if blocker == "abort_slot_in_pause" and read_json(run_dir / "slot-plan.json").get("reason") == "regular":
        # Обновление рекламы не лишает обычную новость штатного переноса.
        moved = _refit_slot(run_dir, latest_ads(run_dir))
        if moved and moved["status"] == "moved":
            stop.unlink(missing_ok=True)
            result = summary(run_dir, None, None)
            if result["machine"] == "PASS":
                print("REVIEW_DRAFT --review", draft_fingerprint(run_dir)[:12])
                return 0
            print("NO_COVER machine_fail")
            return 2
    if blocker:
        if blocker == "duplicate":
            stop.unlink(missing_ok=True)
            write_json(run_dir / "machine.json", {"status": "FAIL", "phase": "draft",
                       "checks": {"duplicate": {"status": "FAIL", "detail": blocker}}})
        else:
            write_json(stop, {"status": blocker})
        print(f"NO_COVER {blocker}")
        return 2
    stop.unlink(missing_ok=True)
    if draft_fingerprint(run_dir) != version:
        print("REFUSE черновик изменился во время сверки канала")
        return 1
    write_json(run_dir / "text-approval.json", {"review_hash": version})
    design = design_chain(str(run_dir), {"problems": [], "notes": []})
    if stop.is_file():
        print("NO_COVER", read_json(stop)["status"])
        return 2
    report(
        run_dir,
        "fn-design",
        design["problems"],
        recovered=" / ".join(design["notes"]),
        files="scripts/compose_photo.py",
        kind="gemini_down" if _gemini_down_problems(design["problems"]) else "",
    )
    result = summary(run_dir, None, design)
    if result["machine"] != "PASS":
        print("NO_COVER machine_fail", ",".join(result.get("failed_checks") or []))
        return 2
    print("REVIEW_IMAGE --review", review_fingerprint(run_dir)[:12])
    return 0


def stage_produce(args) -> int:
    payload, code = produce_run(args.run_dir)
    return emit(payload, code)


def stage_after_copy(args) -> int:
    """Резервная роль уже решила, нужна ли реплика. Второго запроса Gemini нет."""
    run_dir = resolve(args.run_dir)
    copy_status, missing = _cursor_copy_pending(run_dir)
    recovered_story = copy_status == "recovered"
    if copy_status == "needs_llm_copy":
        return emit({"stage": "after_copy", "status": "needs_llm_copy", "missing": missing}, 3)
    if copy_status == "machine_fail":
        _report_cursor_miss(run_dir, missing, recovered=False)
        return emit({"stage": "after_copy", "status": "machine_fail", "missing": missing}, 1)
    if recovered_story:
        _report_cursor_miss(run_dir, missing, recovered=True)
    elif copy_status is None:
        (run_dir / "fallback-attempts.json").unlink(missing_ok=True)
        report(run_dir, "fn-copy", ["Gemini недоступен, помог Cursor"], recovered="текст и голос готовы", kind="gemini_down")
    posts = []
    if not (run_dir / "photo-review.json").exists() and (run_dir / "slot-plan.json").exists():
        taken, posts = _channel_snapshot()
        if parse_iso(read_json(run_dir / "slot-plan.json")["publish_at"]).replace(microsecond=0) in taken:
            return emit({"stage": "after_copy", "status": "slot_busy"}, 2)
    rejected = _before_design(run_dir, posts)
    if rejected:
        return emit({**rejected, "stage": "after_copy"}, 2)
    code, out = run("place_emoji.py", "--run-dir", args.run_dir)
    problems = [f"place_emoji: {out}"] if code else []
    payload = summary(run_dir, {"problems": problems}, None)
    payload["stage"] = "after_copy"
    return emit(payload, 0 if payload["machine"] == "PASS" else 1)


def stage_rework(args) -> int:
    run_dir = resolve(args.run_dir)
    critic = read_json(run_dir / "critic.json") if (run_dir / "critic.json").exists() else {}
    issues = critic.get("issues") or []
    if critic.get("verdict") != "REWORK" or args.target != critic.get("target") or not issues:
        return emit({"stage": "rework", "status": "refused", "detail": "нет такого REWORK критика"}, 1)
    fingerprint = draft_fingerprint if critic.get("phase") == "draft" else review_fingerprint
    if critic.get("review_hash") and critic["review_hash"] != fingerprint(run_dir):
        return emit({"stage": "rework", "status": "refused", "reason": "review_changed"}, 1)
    count_path = run_dir / "critic-reworks.json"
    count = read_json(count_path)["count"] if count_path.exists() else 0
    limit = 1 if _replacement_attempt(run_dir) else 2
    if count >= limit:
        return emit({"stage": "rework", "status": "rejected", "reason": "limit"}, 2)
    write_json(count_path, {"count": count + 1})
    if args.target == "fn-copy":
        voice_only = bool(critic.get("voice_only"))
        start_revision(run_dir, issues, voice_only=voice_only)
        result = _finish_copy(args.run_dir, voice_only=True) if voice_only else copy_chain(args.run_dir)
        fallback = result.get("needs_llm_copy")
        report(
            run_dir, "fn-copy", ["REWORK: " + "; ".join(issues)] + result["problems"],
            recovered="нужен Cursor" if fallback else "повторная проверка",
            kind="gemini_down" if fallback else ("" if result["problems"] else "rework_copy"),
        )
        if fallback:
            prepare_fallback(run_dir)
            return emit({"stage": "rework", "status": "needs_llm_copy"}, 3)
        payload = summary(run_dir, result, None)
    else:
        extreme = extreme_design_issues(issues)
        if not extreme:
            # Косметическая правка не разрешает директору подписать пост за критика.
            (run_dir / "critic.json").unlink(missing_ok=True)
            return emit(
                {"stage": "rework", "status": "kept", "target": "fn-design", "reason": "card_usable", "needs_critic": True},
                0,
            )
        write_json(
            run_dir / "critic.json",
            {"verdict": "REJECT", "target": "fn-design", "issues": extreme},
        )
        report(
            run_dir,
            "fn-design",
            ["REWORK критика: " + "; ".join(extreme)],
            recovered="повторная генерация Kie не запускалась, слот возьмёт другую новость",
            kind="rework_design",
        )
        return emit(
            {
                "stage": "rework",
                "status": "rejected",
                "target": "fn-design",
                "reason": "one_card",
                "machine": "PASS",
            },
            0,
        )
    payload["stage"] = "rework"
    (run_dir / "critic.json").unlink(missing_ok=True)
    return emit(payload, 0 if payload["machine"] == "PASS" else 1)


def _refit_slot(run_dir: Path, ads: list) -> dict | None:
    """Слот открыли до новой рекламы: до отправки он переезжает на свободную минуту, а не встаёт в паузу."""
    plan_path = run_dir / "slot-plan.json"
    plan = read_json(plan_path)
    old = parse_iso(plan["publish_at"])
    now = now_msk()
    if old <= now:
        return None
    conn = connect(memory_dir(repo_root()) / "news.db")
    busy = {moment for moment in occupied_slots(conn) if moment != old}
    why = conflict(old, ads)
    found = relocate(old, ads, busy, now) if why else crowded_overwrite(old, ads, busy, now)
    if not found:
        return {"from": iso(old), "status": "no_slot", "why": why} if why else None
    why = why or "crowded"
    new, reason = found
    run_id = read_json(run_dir / "context.json")["run_id"]
    if not try_lock_slot(conn, new, run_id):
        return {"from": iso(old), "to": iso(new), "status": "busy", "why": why}
    set_slot_status(conn, old, "skipped", run_id)
    plan.update({"replanned_from": plan["publish_at"], "publish_at": iso(new), "reason": reason})
    write_json(plan_path, plan)
    return {"from": iso(old), "to": iso(new), "status": "moved", "why": why}


def stage_publish(args) -> int:
    payload, code = publish_run(args.run_dir)
    return emit(payload, code)


def publish_run(run_dir_rel: str) -> tuple[dict, int]:
    run_dir = resolve(run_dir_rel)
    if not run_matches_profile(run_dir):
        return {"stage": "publish", "status": "refused", "detail": "выпуск другого канала"}, 1
    path = run_dir / "publish-result.json"
    previous = read_json(path) if path.exists() else {}
    if previous.get("status") in {"delivery_unknown", "sent", "scheduled"}:
        # Повторный запуск только сверяет исходную минуту, перенос перед сверкой недопустим.
        code, out = run("publish.py", "--run-dir", run_dir_rel)
        result = read_json(path)
        return {"stage": "publish", **{k: result.get(k) for k in ("status", "publish_at", "message_id", "detail")}}, code
    code, out = run("validate_post.py", "--run-dir", run_dir_rel, "--require-critic")
    if code != 0:
        machine = run_dir / "machine.json"
        if out.startswith("REFUSE нужен PASS") and machine.exists() and read_json(machine).get("status") == "PASS":
            (run_dir / "critic.json").unlink(missing_ok=True)
            write_critic_brief(run_dir)
            return {"stage": "publish", "status": "review_changed"}, 1
        report(run_dir, "fn-publish", [f"gate не пройден: {out}"])
        return {"stage": "publish", "status": "refused", "detail": out}, 1
    day_ads = memory_dir(repo_root()) / "day-ads.json"
    refit = None
    if day_ads.exists():
        # Пока пост готовился, вебхук мог принести новую рекламу: публикация смотрит на последний список.
        latest = read_json(day_ads)
        write_json(run_dir / "ads.json", latest)
        refit = _refit_slot(run_dir, latest.get("items") or [])
        if refit and refit["status"] != "moved" and refit["why"] != "crowded":
            report(run_dir, "fn-publish", [f"слот попал под рекламу, свободной минуты нет: {refit}"], kind="no_free_minute")
            return {"stage": "publish", "status": "slot_in_pause", "refit": refit}, 1
        if refit and refit["status"] == "moved":
            code, out = run("validate_post.py", "--run-dir", run_dir_rel, "--require-critic")
            if code:
                report(run_dir, "fn-publish", [f"после переноса: {out}"])
                return {"stage": "publish", "status": "refused", "detail": out, "refit": refit}, 1
    code, out = run("publish.py", "--run-dir", run_dir_rel)
    result = read_json(run_dir / "publish-result.json") if (run_dir / "publish-result.json").exists() else {}
    status = result.get("status") or "error"
    if code and status in {"send", "schedule", "sent", "scheduled", "dry_run"}:
        status = "error"
    if code and not result.get("detail"):
        result["detail"] = out
    ok = code == 0 and status in {"send", "schedule", "sent", "scheduled", "dry_run"}
    problems = [] if ok else [f"публикация: {status} {result.get('detail', '')}".strip()]
    moved: list[dict] = []
    if status == "scheduled" and day_ads.exists():
        moved = _move_blocked(read_json(day_ads).get("items") or [], "day-ads")
        problems += [f"перенос {move.get('from')}: {move.get('detail')}" for move in moved if move.get("status") != "moved"]
        if run_dir.joinpath("publish-result.json").exists():
            result = read_json(run_dir / "publish-result.json")
            status = result.get("status") or "error"
            ok = status in {"sent", "scheduled"}
    guarded = status in {"duplicate", "abort_too_late", "abort_too_close", "abort_ad_changed"} and len(problems) == 1
    report(run_dir, "fn-publish", problems, kind=status if guarded else "")
    note("FN-PUBLISH", [f"status: {status}", f"message_id: {result.get('message_id', '')}"])
    payload = {
        "stage": "publish",
        "status": status,
        "publish_at": result.get("publish_at"),
        "message_id": result.get("message_id"),
        "mode": result.get("mode"),
    }
    if moved:
        payload["moved"] = moved
    if result.get("detail"):
        payload["detail"] = result["detail"]
    if refit:
        payload["refit"] = refit
    return payload, 0 if ok else 1


def stage_finish(args) -> int:
    return emit(finish_runs([args.run_dir]), 0)


def finish_runs(run_dirs_rel: list[str]) -> dict:
    """Одна сводка трудностей на всю пачку: фиксер видит все слоты, а не только последний."""
    run_dirs = [resolve(item) for item in run_dirs_rel if resolve(item).exists()]
    if not run_dirs:
        return {"stage": "finish", "difficulties": 0, "fixer": "skip", "brief": ""}
    run_dir = run_dirs[-1]
    payload = collect_difficulties(run_dir, run_dirs[:-1])
    for item in run_dirs:
        run("optimize_pipeline.py", "--run-dir", str(item))
    fixer = "needed" if payload["difficulties"] else "skip"
    hard = fixer == "needed"
    if fixer == "skip":
        report(run_dir, "fn-fixer", [])
        note("FN-FIXER", [f"difficulties: {payload['difficulties']}", "fixer: skip (скрипт, без LLM)"])
    run("prune_runs.py", "--days", "2", "--keep", "5")
    result = {
        "stage": "finish",
        "difficulties": payload["difficulties"],
        "fixer": fixer,
        "brief": str(run_dir.relative_to(repo_root()) / "fixer-brief.md") if hard else "",
    }
    if payload.get("expected"):
        result["expected"] = payload["expected"]
    return result


def _batch_path(batch_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{12}", batch_id):
        raise ValueError("invalid batch_id")
    return memory_dir(ROOT) / "batches" / f"{batch_id}.json"


def _read_plan() -> dict:
    plan = read_json(DAY_PLAN) if DAY_PLAN.exists() else {}
    now = now_msk()
    if plan.get("date") != now.date().isoformat():
        # Ночное перебитие могло перейти через полночь во время подготовки.
        if not plan.get("created_at") or not timedelta() <= now - parse_iso(plan["created_at"]) <= timedelta(hours=4):
            return {}
    return plan


def _auto_rework(run_dir_rel: str, payload: dict, code: int) -> tuple[dict, int]:
    """Машинный FAIL до критика чинится скриптом: текст — Gemini по списку проваленных проверок, брак карточки — заменой сюжета."""
    previous = None
    repairable = {"title", "paragraphs", "wording", "subject", "figures", "source_numbers", "people", "ads_in_text",
                  "plagiarism", "comment", "repeat", "quote", "length", "bold_spans"}
    for attempt in range(MAX_AUTO_REWORK):
        failed = set(payload.get("failed_checks") or {})
        if code != 1 or not failed or not failed <= repairable:
            break
        run_dir = resolve(run_dir_rel)
        issues = machine_issues(run_dir)
        caption = run_dir / "caption.json"
        state = (payload["failed_checks"], caption.read_bytes() if caption.exists() else b"")
        if state == previous:
            break
        previous = state
        voice_only = failed == {"comment"}
        start_revision(run_dir, issues, voice_only=voice_only)
        result = _finish_copy(run_dir_rel, voice_only=True) if voice_only else copy_chain(run_dir_rel)
        if result.get("needs_llm_copy"):
            prepare_fallback(run_dir)
            report(run_dir, "fn-copy", result["problems"], kind="gemini_down")
            return {"stage": "produce", "status": "needs_llm_copy"}, 3
        payload = summary(run_dir, result, None)
        report(
            run_dir, "fn-copy",
            [f"машинный FAIL, попытка {attempt + 1}: " + ", ".join(sorted(failed))] + result["problems"],
            recovered="пересобрано скриптом",
            kind="" if result["problems"] else "rework_copy",
        )
        if reject_empty_reaction(run_dir, payload):
            return payload, 2
        code = 0 if payload["machine"] == "PASS" else 1
        payload["status"] = "ok" if code == 0 else "machine_fail"
    return payload, code


def _prepare_one(slot: dict, fresh: bool = False) -> dict:
    command = [
        sys.executable,
        str(ROOT / "scripts" / "open_post.py"),
        "--publish-at",
        slot["publish_at"],
        "--reason",
        slot["reason"],
    ]
    if fresh:
        command.append("--fresh")
    proc = subprocess.run(
        command,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    run_dir_rel = next((line.split("=", 1)[1] for line in proc.stdout.splitlines() if line.startswith("run_dir=")), "")
    item = {"publish_at": slot["publish_at"], "reason": slot["reason"], "run_dir": run_dir_rel}
    if not run_dir_rel:
        item["status"] = "open_error"
        return item
    reused = any(line.strip() == "reused=1" for line in proc.stdout.splitlines())
    story_path = resolve(run_dir_rel) / "story.json"
    if reused and story_path.exists():
        item["title"] = read_json(story_path).get("title")
        return item
    scout, code = scout_run(run_dir_rel)
    if code != 0:
        item["status"] = scout["status"]
        return item
    item["title"] = scout.get("title")
    return item


def _produce_one(item: dict) -> dict:
    payload, code = produce_run(item["run_dir"])
    if payload.get("status") == "slot_busy":
        item["status"] = "slot_busy"
        item["detail"] = payload.get("detail") or ""
        return item
    payload, code = _auto_rework(item["run_dir"], payload, code)
    if code == 0:
        item["status"] = "approved" if payload.get("status") == "approved" else "ready"
    elif code == 3:
        item["status"] = "needs_llm_copy"
    else:
        item["status"] = payload.get("status") or "machine_fail"
        if payload.get("failed_checks"):
            item["failed_checks"] = sorted(payload["failed_checks"])
        run("lock_slot.py", "--run-dir", item["run_dir"], "--status", "skipped")
    return item


def _keep_rhythm(items: list[dict]) -> list[str]:
    """Слоты готовились параллельно: голос не видел соседа. Проверяем заданный интервал между репликами."""
    from write_voice import voice_context

    dropped = []
    for item in sorted(items, key=lambda row: row["publish_at"]):
        if item.get("status") != "ready":
            continue
        run_dir = resolve(item["run_dir"])
        voice = read_json(run_dir / "voice.json") if (run_dir / "voice.json").exists() else {}
        if not voice.get("comment"):
            continue
        skip, _ = voice_context(run_dir, "STATUS: ready")
        if not skip:
            continue
        write_json(run_dir / "voice.json", {"comment": None, "reason": skip, "engine": "rule"})
        if summary(run_dir, None, None)["machine"] != "PASS":
            item["status"] = "machine_fail"
            run("lock_slot.py", "--run-dir", item["run_dir"], "--status", "skipped")
        dropped.append(item["publish_at"])
    return dropped


def _prepared_status(plan: dict) -> dict:
    """Повтор команды в той же пачке не заменяет ещё не проверенные сюжеты."""
    ready, approved, needs_copy = [], [], []
    for rel in plan.get("prepared") or []:
        folder = resolve(rel)
        if _slot_is_out(folder):
            continue
        if (folder / "copy-brief.md").is_file():
            needs_copy.append(rel)
            continue
        machine, decision = folder / "machine.json", folder / "critic.json"
        if not machine.is_file() or read_json(machine).get("status") != "PASS":
            continue
        if critic_approved(folder):
            approved.append(rel)
        elif not decision.exists() and (folder / "critic-brief.md").is_file():
            ready.append(rel)
    return {"stage": "prepare", "status": "ok" if ready or approved or needs_copy else "empty",
            "ready": ready, "approved": approved, "needs_copy": needs_copy, "has_prepared": bool(plan.get("prepared"))}


def stage_prepare(args) -> int:
    """Слоты, которым пора, до критика одним вызовом: open_post + scout по очереди, produce параллельно."""
    plan = _read_plan()
    if not plan:
        return emit({"stage": "prepare", "status": "no_plan", "detail": "нет слотов: сначала pipeline.py day"}, 1)
    if plan.get("created_at") and plan.get("prepared"):
        resumed = _prepared_status(plan)
        return emit(resumed, 0 if resumed["status"] == "ok" else 2)
    slots = plan.get("slots") or []
    if args.skip_regular:
        slots = [slot for slot in slots if slot["reason"] != "regular"]
    try:
        adopt_channel()
    except Exception:
        pass
    with file_lock(memory_dir(repo_root()) / "prepare.lock"):
        taken = {moment.replace(microsecond=0) for moment in occupied_slots(connect(memory_dir(repo_root()) / "news.db"))}
        slots = [slot for slot in slots if parse_iso(slot["publish_at"]).replace(microsecond=0) not in taken]
        if not slots:
            return emit({"stage": "prepare", "status": "empty", "detail": "свободных слотов нет",
                         "has_prepared": bool(plan.get("prepared"))}, 2)
        items = [_prepare_one(slot) for slot in slots]
    opened = [item for item in items if item.get("title")]
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        list(pool.map(_produce_or_replace, opened))
    _keep_rhythm(opened)
    plan["prepared"] = list(dict.fromkeys(
        item["run_dir"] for item in items if item.get("run_dir") and item.get("status") != "slot_busy"
    ))
    write_json(DAY_PLAN, plan)
    ready = [item["run_dir"] for item in items if item.get("status") == "ready"]
    approved = [item["run_dir"] for item in items if item.get("status") == "approved"]
    needs_copy = [item["run_dir"] for item in items if item.get("status") == "needs_llm_copy"]
    skipped = [
        {key: item[key] for key in ("publish_at", "status", "failed_checks", "detail") if item.get(key)}
        for item in items
        if item.get("status") not in {"ready", "approved", "needs_llm_copy"}
    ]
    payload = {"stage": "prepare", "status": "ok" if ready or needs_copy or approved else "empty", "ready": ready}
    payload["has_prepared"] = bool(plan["prepared"])
    if approved:
        payload["approved"] = approved
    if needs_copy:
        payload["needs_copy"] = needs_copy
    if skipped:
        payload["skipped"] = skipped
    note("PREPARE", [f"ready: {len(ready)}", f"needs_copy: {len(needs_copy)}", f"skipped: {len(skipped)}"])
    return emit(payload, 0 if ready or needs_copy or approved else 2)


def _replacement_attempt(run_dir: Path) -> int:
    path = run_dir / "replaced.json"
    if not path.exists():
        return 0
    return int(read_json(path).get("attempt") or 1)


def _billing_block(run_dir: Path) -> str:
    path = run_dir / "design.json"
    if not path.exists():
        return ""
    design = read_json(path)
    if design.get("status") == "ok" and design.get("fallback") == "source":
        return ""
    error = str(design.get("flux_error") or "")
    return error if non_retryable_error(error) else ""


def _release_picked(story: dict) -> None:
    """Карточка не собралась из-за оплаты Kie: сюжет не публиковался и снова доступен."""
    url = canonical_url(story.get("url") or "")
    if not url:
        return
    conn = connect(memory_dir(repo_root()) / "news.db")
    conn.execute("DELETE FROM stories WHERE url = ? AND status = 'picked'", (url,))
    conn.commit()


def _produce_or_replace(item: dict) -> dict:
    """Машинный брак не оставляет минуту пустой: берём следующий сюжет с каналов."""
    item = _produce_one(item)
    while item.get("status") not in {"ready", "approved", "needs_llm_copy", "no_news", "open_error", "exhausted", "billing", "slot_busy"} and item.get("title"):
        replaced = _replace_failed(item["run_dir"])
        if replaced.get("status") == "billing":
            item["status"] = "billing"
            item["detail"] = replaced.get("detail") or ""
            break
        status = replaced.get("status") or "no_news"
        item["status"] = status
        if replaced.get("run_dir"):
            item["run_dir"] = replaced["run_dir"]
        if replaced.get("title"):
            item["title"] = replaced["title"]
        if replaced.get("failed_checks"):
            item["failed_checks"] = replaced["failed_checks"]
        if status in {"exhausted", "no_story", "no_news"} or not replaced.get("title"):
            break
    return item


def _replace_failed(run_dir_rel: str) -> dict:
    """Сюжет не вышел: отклоняем его и готовим другую новость на ту же минуту, до лимита."""
    run_dir = resolve(run_dir_rel)
    result_path = run_dir / "publish-result.json"
    if result_path.exists() and read_json(result_path).get("status") in {"delivery_unknown", "sent", "scheduled", "queued"}:
        return {"status": "slot_busy", "run_dir": run_dir_rel}
    record_replacement(run_dir)
    attempt = _replacement_attempt(run_dir) + 1
    if attempt > REPLACEMENT_LIMIT:
        return {"status": "exhausted", "run_dir": run_dir_rel, "attempt": attempt - 1}
    billing = _billing_block(run_dir)
    if billing and (run_dir / "story.json").exists():
        story = read_json(run_dir / "story.json")
        plan = read_json(run_dir / "slot-plan.json") if (run_dir / "slot-plan.json").exists() else {}
        _release_picked(story)
        return {
            "status": "billing",
            "run_dir": run_dir_rel,
            "publish_at": plan.get("publish_at") or "",
            "title": story.get("title") or "",
            "detail": billing[:200],
        }
    if not (run_dir / "story.json").exists() or not (run_dir / "slot-plan.json").exists():
        return {"status": "no_story", "run_dir": run_dir_rel}
    story = read_json(run_dir / "story.json")
    plan = read_json(run_dir / "slot-plan.json")
    if story.get("url"):
        remember_story(connect(memory_dir(repo_root()) / "news.db"), story, "rejected")
    slot = {"publish_at": plan["publish_at"], "reason": plan.get("reason") or "regular"}
    previous = {"title": story.get("title") or "", "url": story.get("url") or "", "attempt": attempt}
    item = _prepare_one(slot, fresh=True)
    new_rel = item.get("run_dir") or ""
    if new_rel:
        write_json(resolve(new_rel) / "replaced.json", previous)
    payload = {
        "status": item.get("status") or "no_news",
        "run_dir": new_rel,
        "publish_at": slot["publish_at"],
        "title": item.get("title") or "",
        "replaced": previous["title"],
    }
    if not item.get("title"):
        return payload
    item = _produce_one(item)
    if DAY_PLAN.exists() and new_rel:
        day = read_json(DAY_PLAN)
        prepared = list(day.get("prepared") or [])
        if run_dir_rel in prepared and run_dir_rel != new_rel:
            # При переносе меняется имя каталога. Не обрабатывать старую минуту повторно.
            day["prepared"] = list(dict.fromkeys(new_rel if rel == run_dir_rel else rel for rel in prepared))
            write_json(DAY_PLAN, day)
    payload["status"] = item.get("status") or "machine_fail"
    payload["title"] = item.get("title") or ""
    if item.get("failed_checks"):
        payload["failed_checks"] = item["failed_checks"]
    return payload


def _queue_replacement(run_dir_rel: str, plan: dict, replacements: list[dict], posts: list[dict]) -> bool:
    """Другая новость на ту же минуту. True — её ещё должен посмотреть критик."""
    replaced = _replace_failed(run_dir_rel)
    if replaced.get("status") == "billing":
        return False
    while replaced.get("status") not in {"ready", "needs_llm_copy", "exhausted", "no_story", "no_news", "billing", "slot_busy", "open_error"} and replaced.get("title"):
        nxt = replaced.get("run_dir") or run_dir_rel
        replaced = _replace_failed(nxt)
    if replaced.get("status") not in {"ready", "needs_llm_copy"}:
        return False
    replacements.append(replaced)
    posts.append(
        {
            "publish_at": plan.get("publish_at") or replaced.get("publish_at"),
            "status": "replaced",
            "title": replaced.get("title") or "",
            "run_dir": replaced.get("run_dir") or "",
        }
    )
    return True


def stage_replace(args) -> int:
    payload = _replace_failed(args.run_dir)
    payload["stage"] = "replace"
    return emit(payload, 0 if payload["status"] in {"ready", "needs_llm_copy"} else 2)


def _slot_is_out(run_dir: Path) -> bool:
    path = run_dir / "publish-result.json"
    if not path.exists():
        return False
    return read_json(path).get("status") in {"sent", "scheduled", "dry_run"}


def _remember_unfilled(posts: list[dict], unfilled: list[dict], plan: dict, status: str) -> None:
    moment = plan.get("publish_at")
    row = {"publish_at": moment, "status": status}
    posts.append(row)
    if moment and not any(item.get("publish_at") == moment for item in unfilled):
        unfilled.append(row)


def stage_release(args) -> int:
    """Публикует все слоты пачки с PASS критика и закрывает выпуск одной сводкой.

    Минута без sent/scheduled не считается закрытой: нет вердикта, дубль или машинный брак
    снова ищут другую новость. Пустой слот остаётся в unfilled, а не пропадает за fixer.
    """
    prepared = _read_plan().get("prepared") or []
    if not prepared:
        return emit({"stage": "release", "status": "no_plan", "detail": "сначала pipeline.py prepare"}, 1)
    posts = []
    replacements: list[dict] = []
    unfilled: list[dict] = []
    uncertain: list[dict] = []
    published = 0
    for run_dir_rel in prepared:
        run_dir = resolve(run_dir_rel)
        if not run_dir.exists() or not (run_dir / "slot-plan.json").exists():
            unfilled.append({"run_dir": run_dir_rel, "status": "missing_plan"})
            continue
        if _slot_is_out(run_dir):
            continue
        plan = read_json(run_dir / "slot-plan.json")
        previous_path = run_dir / "publish-result.json"
        if previous_path.exists() and read_json(previous_path).get("status") == "delivery_unknown":
            payload, code = publish_run(run_dir_rel)
            posts.append(payload)
            if not code and payload["status"] in {"sent", "scheduled"}:
                published += 1
            else:
                uncertain.append({"publish_at": plan["publish_at"], "status": "delivery_unknown"})
            continue
        if (run_dir / "cover-stop.json").is_file():
            status = read_json(run_dir / "cover-stop.json")["status"]
            row = {"publish_at": plan.get("publish_at"), "status": status}
            posts.append(row)
            if status not in {"slot_busy", "already_reserved", "abort_ad_changed", "already_processed"}:
                unfilled.append(row)
            continue
        if (run_dir / "copy-brief.md").exists():
            replacements.append({"run_dir": run_dir_rel, "publish_at": plan["publish_at"], "status": "needs_llm_copy"})
            continue
        if (not (run_dir / "machine.json").exists() or not (run_dir / "story.json").exists()
                or read_json(run_dir / "machine.json").get("status") != "PASS"):
            if _queue_replacement(run_dir_rel, plan, replacements, posts):
                continue
            _remember_unfilled(posts, unfilled, plan, "unfilled")
            continue
        critic = read_json(run_dir / "critic.json") if (run_dir / "critic.json").exists() else {}
        verdict = critic.get("verdict") or "missing"
        if verdict == "missing" and (run_dir / "critic-brief.md").is_file():
            # Незавершённая проверка не является отказом. Не затираем готовую обложку.
            replacements.append({"run_dir": run_dir_rel, "publish_at": plan["publish_at"], "status": "ready"})
            continue
        if verdict != "PASS":
            if _queue_replacement(run_dir_rel, plan, replacements, posts):
                continue
            machine_path = run_dir / "machine.json"
            if machine_path.exists() and read_json(machine_path).get("status") == "PASS":
                run("lock_slot.py", "--run-dir", run_dir_rel, "--status", "skipped")
                _remember_unfilled(posts, unfilled, plan, f"critic_{verdict.lower()}")
            else:
                _remember_unfilled(posts, unfilled, plan, "unfilled")
            continue
        payload, code = publish_run(run_dir_rel)
        status = str(payload.get("status") or "")
        # Другой сюжет лечит только редакционный отказ и дубль. Сбой канала останется у любой замены.
        if status == "review_changed":
            replacements.append({"run_dir": run_dir_rel, "publish_at": plan["publish_at"], "status": "ready"})
            continue
        if status in {"duplicate", "refused"}:
            if _queue_replacement(run_dir_rel, plan, replacements, posts):
                continue
            _remember_unfilled(posts, unfilled, plan, status or "unfilled")
            continue
        if code or status not in {"sent", "scheduled", "dry_run"}:
            post = {key: payload[key] for key in ("publish_at", "status", "moved", "refit", "detail") if payload.get(key)}
            post.setdefault("publish_at", plan["publish_at"])
            posts.append(post)
            if status == "delivery_unknown":
                uncertain.append(post)
            elif status != "abort_ad_changed":
                unfilled.append(post)
            continue
        published += status in {"sent", "scheduled"} and payload.get("detail") not in {"minute_already_taken", "slot_already_occupied"}
        post = {key: payload[key] for key in ("publish_at", "status", "moved", "refit", "detail") if payload.get(key)}
        if (run_dir / "story.json").exists():
            post["title"] = read_json(run_dir / "story.json").get("title")
        posts.append(post)
    if replacements:
        body = {
            "stage": "release",
            "status": "needs_critic",
            "published": published,
            "posts": posts,
            "replacements": replacements,
            "fixer": "skip",
        }
        if uncertain:
            body["needs_reconciliation"] = uncertain
        if unfilled:
            body["unfilled"] = unfilled
        return emit(body, 0)
    final_runs = _read_plan().get("prepared") or prepared
    covers = cover_report([resolve(rel) for rel in final_runs])
    finish = finish_runs(final_runs)
    payload = {"stage": "release", "published": published, "posts": posts, **{k: v for k, v in finish.items() if k != "stage"}}
    if covers:
        payload["covers"] = covers
    if unfilled:
        payload["unfilled"] = unfilled
        payload["status"] = "unfilled"
    if uncertain:
        payload.update(status="delivery_unknown", needs_reconciliation=uncertain)
    return emit(payload, 0)


def main() -> int:
    global DAY_PLAN, COMPACT
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "stage",
        choices=["gate", "day", "prepare", "scout", "produce", "after_copy", "rework", "publish", "release", "replace", "finish"],
    )
    parser.add_argument("--run-dir")
    parser.add_argument("--target", choices=["fn-copy", "fn-design"], default="fn-copy")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--skip-regular", action="store_true")
    parser.add_argument("--compact", action="store_true", help="краткая сводка для Director")
    parser.add_argument("--batch-id", help="пачка из day --compact для prepare и release")
    args = parser.parse_args()
    COMPACT = args.compact
    if args.batch_id:
        if args.stage not in {"prepare", "release"} or not re.fullmatch(r"[a-f0-9]{12}", args.batch_id):
            parser.error("--batch-id требуется только для prepare и release в формате 12 hex")
        DAY_PLAN = _batch_path(args.batch_id)
    elif COMPACT and args.stage in {"prepare", "release"}:
        parser.error("укажите --batch-id из day --compact")
    if args.stage not in {"gate", "day", "prepare", "release"} and not args.run_dir:
        parser.error("--run-dir required")
    if args.run_dir and not run_matches_profile(resolve(args.run_dir)):
        return emit({"stage": args.stage, "status": "refused", "detail": "выпуск другого канала"}, 1)
    handlers = {
        "gate": stage_gate,
        "day": stage_day,
        "prepare": stage_prepare,
        "release": stage_release,
        "replace": stage_replace,
        "scout": stage_scout,
        "produce": stage_produce,
        "after_copy": stage_after_copy,
        "rework": stage_rework,
        "publish": stage_publish,
        "finish": stage_finish,
    }
    if args.stage in {"prepare", "release"}:
        with file_lock(DAY_PLAN.with_suffix(".lock")):
            return handlers[args.stage](args)
    return handlers[args.stage](args)


if __name__ == "__main__":
    raise SystemExit(main())
