#!/usr/bin/env python3
"""Механические этапы выпуска одним вызовом. Модель нужна только критику и при сбоях.

Этапы:
  gate     doctor + start_run + реклама + слот. Холостой запуск удаляет run_dir.
  scout    блокировка слота + новости дня + память.
  produce  текст/emoji/голос/caption и фото/карточка/ревью параллельно.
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
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.ads import select_ad_entries  # noqa: E402
from newsagent.ads_watch import adopt_channel, read_state, sync  # noqa: E402
from newsagent.sender import safe_error  # noqa: E402
from newsagent.channels import normalize_messages, read_inbox  # noqa: E402
from newsagent.design_review import extreme_design_issues  # noqa: E402
from newsagent.difficulties import EXPECTED, collect_difficulties, report_difficulty  # noqa: E402
from newsagent.flux import load_model, non_retryable_error  # noqa: E402
from newsagent.memory import canonical_url, connect, occupied_slots, remember_story, set_slot_status, try_lock_slot  # noqa: E402
from newsagent.replan import conflict, crowded_overwrite, relocate  # noqa: E402
from newsagent.runtime import iso, load_dotenv, now_msk, parse_iso, read_json, repo_root, write_json  # noqa: E402
from newsagent.schedule import (  # noqa: E402
    BATCH_FROM,
    DAILY_REGULAR_POSTS,
    batch_slots,
    day_slots,
    next_prepare_at,
    next_publish,
    prepare_wakes,
    slots_due,
)
from newsagent.wakes import arm_wakes  # noqa: E402

HANDOFF = ROOT / ".cursor" / "football-news-handoff.md"
DAY_PLAN = ROOT / "memory" / "day-plan.json"
FINAL_CHECKS = {"memory", "slot", "photo", "reaction", "subject", "stale"}
DESIGN_CHECKS = {"design", "photo_review"}
MAX_AUTO_REWORK = 2
# Слот не остаётся пустым: другая новость, в том числе чуть старше. Дальше лента кончилась.
REPLACEMENT_LIMIT = 12


def run(script: str, *args: str) -> tuple[int, str]:
    budget = {"compose_photo.py": 900, "publish.py": 360, "inspect_photo.py": 420}.get(script, 300)
    try:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / script), *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=budget,
        )
    except subprocess.TimeoutExpired:
        return 124, f"{script} timeout after {budget}s"
    lines = [line for line in (proc.stdout + proc.stderr).splitlines() if line.strip()]
    return proc.returncode, (lines[-1] if lines else "")


def emit(payload: dict, code: int) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return code


def note(block: str, lines: list[str]) -> None:
    if HANDOFF.exists():
        with HANDOFF.open("a", encoding="utf-8") as handle:
            handle.write(f"\n=== {block} ===\n" + "\n".join(lines) + "\n")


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


def _fallback_ads() -> list[dict]:
    """Канал рекламы не прочитался: последний известный список + текст, пришедший вебхуком."""
    known = {item["time"]: item for item in read_state().get("items") or []}
    for item in select_ad_entries(normalize_messages(read_inbox())):
        known[item["time"]] = item
    return [known[key] for key in sorted(known)]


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
    code, out = run("start_run.py", "--run-id", f"dayplan-{now_msk().strftime('%Y%m%d')}")
    run_dir_rel = out.split("=", 1)[1] if out.startswith("run_dir=") else ""
    if code != 0 or not run_dir_rel:
        return emit({"stage": args.stage, "status": "start_error", "detail": out}, 1)
    run_dir = resolve(run_dir_rel)
    code, out = run("fetch_ads.py", "--run-dir", run_dir_rel)
    ads_payload = read_json(run_dir / "ads.json") if (run_dir / "ads.json").exists() else {}
    warning = ""
    if code != 0 or ads_payload.get("status") != "ok":
        warning = f"канал рекламы не прочитан ({out}); взят последний известный список и текст из вебхука"
        items = _fallback_ads()
        ads_payload = {"status": "ok", "reader": "fallback", "stale": True, "items": items, "slots": [item["time"] for item in items]}
    write_json(repo_root() / "memory" / "day-ads.json", ads_payload)
    ads = ads_payload.get("items") or []
    shutil.rmtree(run_dir, ignore_errors=True)
    conn = connect(repo_root() / "memory" / "news.db")
    channel_warning = ""
    try:
        adopted = adopt_channel()
        if adopted.get("status") != "ok":
            channel_warning = f"отложка канала не сверена: {adopted.get('why')}"
    except Exception as exc:  # noqa: BLE001
        channel_warning = f"отложка канала не прочитана: {safe_error(exc)}"
    moved = _move_blocked(ads, ads_payload.get("reader") or "")
    alerts = [move for move in moved if move.get("status") != "moved"]
    now = now_msk()
    pending = batch_slots(now, ads, occupied_slots(conn))
    due = slots_due(now, pending, ads)

    def pack(items: list[dict]) -> list[dict]:
        return [{"publish_at": iso(item["publish_at"]), "reason": item["reason"]} for item in items]

    timetable = pack(pending)
    slots = pack(due)
    extra = {"moved": moved, "timetable": timetable}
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
        if extra["regulars"] < DAILY_REGULAR_POSTS:
            extra["grid_warning"] = f"обычных постов {extra['regulars']} из {DAILY_REGULAR_POSTS}"
    write_json(
        DAY_PLAN,
        {"date": now.date().isoformat(), "timetable": timetable, "slots": slots, "prepared": []},
    )
    if not slots:
        plan = next_publish(now, ads, occupied_slots(conn)) or {}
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


def _finish_copy(run_dir_rel: str) -> dict:
    for script in ("place_emoji.py", "write_voice.py", "render_caption.py"):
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
        result["notes"].append("Kie недоступна, на проверку передан исходник без обработки")
    result["engine"] = design.get("engine")
    result["review"] = out.split("=", 1)[-1] if out else ""
    return result


def summary(run_dir: Path, copy: dict | None, design: dict | None) -> dict:
    payload: dict = {"stage": "produce"}
    if copy is not None:
        payload["copy"] = "needs_llm" if copy.get("needs_llm_copy") else ("ok" if not copy["problems"] else "issues")
    problems = (copy or {}).get("problems", []) + (design or {}).get("problems", [])
    if problems:
        payload["problems"] = problems
    if design is not None:
        payload["design_engine"] = design.get("engine")
        payload["photo_review"] = design.get("review")
        if design.get("notes"):
            payload["notes"] = design["notes"]
    (run_dir / "machine.json").unlink(missing_ok=True)
    code, out = run("validate_post.py", "--run-dir", str(run_dir))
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
    if published is not None and slot_at is not None:
        hours = (slot_at - published).total_seconds() / 3600
        return f"Возраст источника к минуте слота: {hours:.1f} ч. Порог итога матча: 0.5 ч."
    raw = story.get("age_hours")
    if isinstance(raw, (int, float)):
        return (
            f"Возраст источника к минуте слота: {float(raw):.1f} ч "
            "(к отбору, минута слота не указана). Порог итога матча: 0.5 ч."
        )
    return (
        "Возраст источника к минуте слота: неизвестен. Порог итога матча: 0.5 ч. "
        "Итог матча при неизвестном возрасте — REJECT."
    )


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
    source = str(copy.get("source_text") or "")[:3000]
    summary_text = str(story.get("summary") or "")
    kind = read_json(run_dir / "photo-kind.json") if (run_dir / "photo-kind.json").exists() else {}
    facts = [str(item).strip() for item in (kind.get("facts") or []) if str(item).strip()]
    numbers = [str(item).strip() for item in (kind.get("numbers") or design.get("numbers_before") or []) if str(item).strip()]
    image = run_dir / str(design.get("file") or "designed.jpg")
    if image.is_relative_to(repo_root()):
        image = image.relative_to(repo_root())
    lines = [
        "# Пост на проверку",
        "",
        f"Картинка: `{image}` (engine: {design.get('engine') or '?'})",
        *(
            [
                "Kie недоступна: картинка — исходное фото байт в байт, без обработки. Чужую рамку не считай браком и не заказывай перерисовку. Если на фото другой человек или другой сюжет — REJECT «на фото другой сюжет»."
            ]
            if design.get("fallback") == "source"
            else []
        ),
        f"Значки в начале заголовка (теги): {', '.join(crests) or 'нет'}",
        f"Клубы сюжета: {', '.join(story.get('clubs') or []) or 'не определены'}",
        f"Источник вышел: {story.get('published_at') or 'неизвестно'}, возраст {story.get('age_hours', '?')} ч",
        _slot_age_line(story, run_dir),
        f"Цифры источника: {', '.join(numbers) or 'на картинке чисел нет'}",
    ]
    if design.get("source_file") and design.get("fallback") != "source":
        lines.append(f"Оригинал для сверки: `{run_dir / design['source_file']}`")
        lines.append(f"Макет {design.get('subtype') or design.get('template')}, бейдж «{design.get('badge')}», заголовок «{design.get('headline')}». Проверь каждую букву и соответствие подписи после правок.")
    if story.get("visual") == "infographic":
        lines.append(
            "Картинка источника — инфографика (таблица, рейтинг или список стоимостей). "
            "На карточке канала те же строки и цифры. Портрет вместо списка — REWORK fn-design «чужая инфографика»."
        )
    if facts:
        lines.append("Факты картинки источника, они же должны быть на готовой карточке:")
        lines.extend(f"- {item}" for item in facts)
    lines += [
        "Решение: сначала смысл. Читатель источник не видел. Из заголовка, абзаца и слов на карточке должно быть ясно, что произошло, с кем и почему это новость. Обрывок, панчлайн, кличка или «он тоже за клуб» без события — не пост. Сомнение в смысле — REJECT. Факт есть в источнике или в «Фактах картинки», но в пост не попал — REWORK fn-copy «в посте не сказано, что случилось». Факта нет нигде — REJECT «из поста неясно, что случилось», не выдумывай. Совпадение заголовка с источником смысл не заменяет. Сомнение в пальцах и свете карточки — PASS.",
        "Итог матча решай по смыслу поста и картинки, не по списку слов. Счёт, гол, победа, ничья, поражение, серия пенальти, выход или вылет на любой стадии, табло на картинке — это итог. Если возраст к минуте слота больше 0.5 ч или неизвестен — REJECT «матч уже не в моменте», не REWORK. Жеребьёвка «достался соперник» итогом не является.",
        "",
        "## Готовый пост",
        "",
        str(caption.get("plain") or (run_dir / "caption.html").read_text(encoding="utf-8")).strip(),
        "",
        "## Источник",
        "",
    ]
    title_text = str(story.get("title") or "")
    if title_text and title_text not in source:
        lines.append(f"title: {title_text}")
    if summary_text and summary_text not in source:
        lines.append(f"summary: {summary_text}")
    lines += ["", source.strip(), ""]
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
            remember_story(connect(repo_root() / "memory" / "news.db"), story, "rejected")
    payload["status"] = "rejected"
    detail = str(payload["failed_checks"]["reaction"])
    payload["reason"] = "statement_without_content" if detail.startswith("заявление") else "reaction_without_words"
    return True


def _channel_taken_minutes() -> set[datetime]:
    """Минуты, на которые в канале уже стоит отложка или пост. preparing сюда не входит: это свой текущий слот."""
    try:
        adopt_channel()
    except Exception:
        pass
    conn = connect(repo_root() / "memory" / "news.db")
    taken: set[datetime] = set()
    for row in conn.execute("SELECT publish_at FROM slots WHERE status IN ('scheduled', 'queued', 'sent', 'delivery_unknown')"):
        taken.add(parse_iso(row["publish_at"]).replace(microsecond=0))
    return taken


def produce_run(run_dir_rel: str) -> tuple[dict, int]:
    run_dir = resolve(run_dir_rel)
    plan_path = run_dir / "slot-plan.json"
    slot_key = str(read_json(plan_path).get("publish_at") or "") if plan_path.exists() else ""
    if slot_key and parse_iso(slot_key).replace(microsecond=0) in _channel_taken_minutes():
        return {"stage": "produce", "status": "slot_busy", "detail": "на эту минуту в канале уже есть пост"}, 2
    load_model(run_dir, slot_key or run_dir.name)
    # Сначала факты с картинки, затем заголовок. Голос и отрисовка уже независимы.
    design = _prepare_photo(run_dir_rel)
    copy = {"problems": []} if design["problems"] else _write_copy(run_dir_rel)
    if not design["problems"] and not copy["problems"]:
        with ThreadPoolExecutor(max_workers=2) as pool:
            voice = pool.submit(_finish_copy, run_dir_rel)
            design = design_chain(run_dir_rel, design)
            copy = voice.result()
    gemini_only = bool(copy["problems"]) and all(item.startswith("Gemini") for item in copy["problems"])
    report(
        run_dir,
        "fn-copy",
        copy["problems"],
        recovered="см. produce",
        files="scripts/write_copy.py",
        kind="gemini_down" if gemini_only else "",
    )
    report(run_dir, "fn-design", design["problems"], recovered="; ".join(design["notes"]), files="scripts/compose_photo.py")
    payload = summary(run_dir, copy, design)
    if copy.get("needs_llm_copy"):
        payload["status"] = "needs_llm_copy"
        return payload, 3
    if reject_empty_reaction(run_dir, payload):
        note("PRODUCE", ["rejected: нет слов первой стороны"])
        return payload, 2
    payload["status"] = "ok" if payload["machine"] == "PASS" else "machine_fail"
    note("PRODUCE", [f"copy: {payload.get('copy')}", f"design: {payload.get('design_engine')}", f"machine: {payload['machine']}"])
    return payload, 0 if payload["machine"] == "PASS" else 1


def stage_produce(args) -> int:
    payload, code = produce_run(args.run_dir)
    return emit(payload, code)


def stage_after_copy(args) -> int:
    """После ручного copy.json (Gemini недоступен): emoji, голос, caption, проверка."""
    run_dir = resolve(args.run_dir)
    problems = []
    for script in ("place_emoji.py", "render_caption.py"):
        code, out = run(script, "--run-dir", args.run_dir)
        if code != 0:
            problems.append(f"{script}: {out}")
    voice_path = run_dir / "voice.json"
    voice_missing = (not voice_path.exists()) or read_json(voice_path).get("reason") == "gemini_unavailable"
    if voice_missing:
        code, out = run("write_voice.py", "--run-dir", args.run_dir)
        if code == 3:
            return emit(
                {
                    "stage": "after_copy",
                    "status": "needs_llm_copy",
                    "detail": f"Gemini не написал голос: {out}",
                },
                3,
            )
        if code != 0:
            problems.append(f"write_voice: {out}")
        run("render_caption.py", "--run-dir", args.run_dir)
    design = None
    if not (run_dir / "photo-review.json").exists():
        design = design_chain(args.run_dir)
        problems += design["problems"]
    payload = summary(run_dir, {"problems": problems}, design)
    payload["stage"] = "after_copy"
    payload["problems"] = problems
    return emit(payload, 0 if payload["machine"] == "PASS" else 1)


def stage_rework(args) -> int:
    run_dir = resolve(args.run_dir)
    critic = read_json(run_dir / "critic.json") if (run_dir / "critic.json").exists() else {}
    issues = critic.get("issues") or machine_issues(run_dir)
    if args.target == "fn-copy":
        (run_dir / "critic.json").unlink(missing_ok=True)
        write_json(run_dir / "rework.json", {"issues": issues})
        result = copy_chain(args.run_dir)
        report(
            run_dir,
            "fn-copy",
            ["REWORK: " + "; ".join(issues)] + result["problems"],
            recovered="текст переписан Gemini",
            kind="" if result["problems"] else "rework_copy",
        )
        payload = summary(run_dir, result, None)
        if result.get("needs_llm_copy"):
            payload["status"] = "needs_llm_copy"
            return emit(payload, 3)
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
    conn = connect(repo_root() / "memory" / "news.db")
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
    path = run_dir / "publish-result.json"
    previous = read_json(path) if path.exists() else {}
    if previous.get("status") in {"delivery_unknown", "sent", "scheduled"}:
        # Повторный запуск только сверяет исходную минуту, перенос перед сверкой недопустим.
        code, out = run("publish.py", "--run-dir", run_dir_rel)
        result = read_json(path)
        return {"stage": "publish", **{k: result.get(k) for k in ("status", "publish_at", "message_id", "detail")}}, code
    code, out = run("validate_post.py", "--run-dir", run_dir_rel, "--require-critic")
    if code != 0:
        report(run_dir, "fn-publish", [f"gate не пройден: {out}"])
        return {"stage": "publish", "status": "refused", "detail": out}, 1
    day_ads = repo_root() / "memory" / "day-ads.json"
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
    guarded = status in {"duplicate", "abort_too_late", "abort_too_close"} and len(problems) == 1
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


def _read_plan() -> dict:
    plan = read_json(DAY_PLAN) if DAY_PLAN.exists() else {}
    if plan.get("date") != now_msk().date().isoformat():
        return {}
    return plan


def _auto_rework(run_dir_rel: str, payload: dict, code: int) -> tuple[dict, int]:
    """Машинный FAIL до критика чинится скриптом: текст — Gemini по списку проваленных проверок, брак карточки — заменой сюжета."""
    for attempt in range(MAX_AUTO_REWORK):
        failed = set(payload.get("failed_checks") or {})
        if code != 1 or not failed or failed & FINAL_CHECKS or any(name.endswith(".json") for name in failed):
            break
        run_dir = resolve(run_dir_rel)
        if failed & DESIGN_CHECKS:
            # Карточка уже один раз ушла в Kie. Повтор той же новости кредиты не тратит.
            break
        else:
            write_json(run_dir / "rework.json", {"issues": machine_issues(run_dir)})
            result = copy_chain(run_dir_rel)
            payload = summary(run_dir, result, None)
            if result.get("needs_llm_copy"):
                payload["status"] = "needs_llm_copy"
                return payload, 3
            kind = "rework_copy"
        report(
            run_dir,
            "fn-design" if kind == "rework_design" else "fn-copy",
            [f"машинный FAIL, попытка {attempt + 1}: " + ", ".join(sorted(failed))] + result["problems"],
            recovered="пересобрано скриптом",
            kind="" if result["problems"] else kind,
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
        item["status"] = "ready"
    elif code == 3:
        item["status"] = "needs_llm_copy"
    else:
        item["status"] = payload.get("status") or "machine_fail"
        if payload.get("failed_checks"):
            item["failed_checks"] = sorted(payload["failed_checks"])
        run("lock_slot.py", "--run-dir", item["run_dir"], "--status", "skipped")
    return item


def _keep_rhythm(items: list[dict]) -> list[str]:
    """Слоты готовились параллельно: голос не видел соседа. Две реплики подряд — у позднего поста реплику снимаем."""
    from write_voice import previous_post

    dropped = []
    for item in sorted(items, key=lambda row: row["publish_at"]):
        if item.get("status") != "ready":
            continue
        run_dir = resolve(item["run_dir"])
        voice = read_json(run_dir / "voice.json") if (run_dir / "voice.json").exists() else {}
        previous = previous_post(run_dir)
        if not voice.get("comment") or not (previous and previous.get("comment")):
            continue
        write_json(run_dir / "voice.json", {"comment": None, "reason": "rhythm_previous_had_comment", "engine": "rule"})
        run("render_caption.py", "--run-dir", item["run_dir"])
        if summary(run_dir, None, None)["machine"] != "PASS":
            item["status"] = "machine_fail"
            run("lock_slot.py", "--run-dir", item["run_dir"], "--status", "skipped")
        dropped.append(item["publish_at"])
    return dropped


def stage_prepare(args) -> int:
    """Слоты, которым пора, до критика одним вызовом: open_post + scout по очереди, produce параллельно."""
    plan = _read_plan()
    if not plan:
        return emit({"stage": "prepare", "status": "no_plan", "detail": "нет слотов: сначала pipeline.py day"}, 1)
    slots = plan.get("slots") or []
    if args.skip_regular:
        slots = [slot for slot in slots if slot["reason"] != "regular"]
    try:
        adopt_channel()
    except Exception:
        pass
    taken = {moment.replace(microsecond=0) for moment in occupied_slots(connect(repo_root() / "memory" / "news.db"))}
    slots = [slot for slot in slots if parse_iso(slot["publish_at"]).replace(microsecond=0) not in taken]
    if not slots:
        return emit({"stage": "prepare", "status": "empty", "detail": "свободных слотов нет"}, 2)
    items = [_prepare_one(slot) for slot in slots]
    opened = [item for item in items if item.get("title")]
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        list(pool.map(_produce_or_replace, opened))
    _keep_rhythm(opened)
    plan["prepared"] = [item["run_dir"] for item in items if item.get("run_dir")]
    write_json(DAY_PLAN, plan)
    ready = [item["run_dir"] for item in items if item.get("status") == "ready"]
    needs_copy = [item["run_dir"] for item in items if item.get("status") == "needs_llm_copy"]
    skipped = [
        {key: item[key] for key in ("publish_at", "status", "failed_checks", "detail") if item.get(key)}
        for item in items
        if item.get("status") not in {"ready", "needs_llm_copy"}
    ]
    payload = {"stage": "prepare", "status": "ok" if ready or needs_copy else "empty", "ready": ready}
    if needs_copy:
        payload["needs_copy"] = needs_copy
    if skipped:
        payload["skipped"] = skipped
    note("PREPARE", [f"ready: {len(ready)}", f"needs_copy: {len(needs_copy)}", f"skipped: {len(skipped)}"])
    return emit(payload, 0 if ready or needs_copy else 2)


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
    conn = connect(repo_root() / "memory" / "news.db")
    conn.execute("DELETE FROM stories WHERE url = ? AND status = 'picked'", (url,))
    conn.commit()


def _produce_or_replace(item: dict) -> dict:
    """Машинный брак не оставляет минуту пустой: берём следующий сюжет с каналов."""
    item = _produce_one(item)
    while item.get("status") not in {"ready", "needs_llm_copy", "no_news", "open_error", "exhausted", "billing", "slot_busy"} and item.get("title"):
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
        remember_story(connect(repo_root() / "memory" / "news.db"), story, "rejected")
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
    published = 0
    for run_dir_rel in prepared:
        run_dir = resolve(run_dir_rel)
        if not run_dir.exists() or not (run_dir / "slot-plan.json").exists():
            continue
        if _slot_is_out(run_dir):
            continue
        plan = read_json(run_dir / "slot-plan.json")
        previous_path = run_dir / "publish-result.json"
        if previous_path.exists() and read_json(previous_path).get("status") == "delivery_unknown":
            payload, code = publish_run(run_dir_rel)
            posts.append(payload)
            published += code == 0 and payload["status"] in {"sent", "scheduled"}
            continue
        if not (run_dir / "machine.json").exists() or not (run_dir / "story.json").exists():
            if _queue_replacement(run_dir_rel, plan, replacements, posts):
                continue
            _remember_unfilled(posts, unfilled, plan, "unfilled")
            continue
        critic = read_json(run_dir / "critic.json") if (run_dir / "critic.json").exists() else {}
        verdict = critic.get("verdict") or "missing"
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
        if status in {"duplicate", "refused"}:
            if _queue_replacement(run_dir_rel, plan, replacements, posts):
                continue
            _remember_unfilled(posts, unfilled, plan, status or "unfilled")
            continue
        if code or status not in {"sent", "scheduled", "dry_run"}:
            post = {key: payload[key] for key in ("publish_at", "status", "moved", "refit", "detail") if payload.get(key)}
            posts.append(post)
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
        if unfilled:
            body["unfilled"] = unfilled
        return emit(body, 0)
    finish = finish_runs(prepared)
    payload = {"stage": "release", "published": published, "posts": posts, **{k: v for k, v in finish.items() if k != "stage"}}
    if unfilled:
        payload["unfilled"] = unfilled
        payload["status"] = "unfilled"
    return emit(payload, 0)


def main() -> int:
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
    args = parser.parse_args()
    if args.stage not in {"gate", "day", "prepare", "release"} and not args.run_dir:
        parser.error("--run-dir required")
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
    return handlers[args.stage](args)


if __name__ == "__main__":
    raise SystemExit(main())
