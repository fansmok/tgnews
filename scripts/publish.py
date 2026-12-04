#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent import outbox  # noqa: E402
from newsagent.ads_watch import current_ads, sync  # noqa: E402
from newsagent.memory import (  # noqa: E402
    connect,
    move_slot,
    occupied_slots,
    release_story_reservation,
    remember_story,
    reserve_story,
    set_slot_status,
)
from newsagent.replan import conflict, relocate  # noqa: E402
from newsagent.runtime import iso, load_dotenv, now_msk, parse_iso, read_json, repo_root, write_json  # noqa: E402
from newsagent.schedule import SCHEDULE_BUFFER, delivery_mode  # noqa: E402
from newsagent.sender import safe_error, send_bot, send_user  # noqa: E402,F401


def run_dir_from(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else repo_root() / path


def relative(run_dir: Path) -> str:
    try:
        return str(run_dir.resolve().relative_to(repo_root()))
    except ValueError:
        return str(run_dir)


def fresh_ads(run_dir: Path) -> tuple[list, str]:
    """Реклама на момент отправки, а не на момент gate: за время выпуска расписание могли поменять."""
    stored = read_json(run_dir / "ads.json")
    fallback = stored.get("items") or [parse_iso(item) for item in stored.get("slots") or []]
    try:
        items, reader = current_ads()
    except Exception as exc:  # noqa: BLE001
        return fallback, f"stale ({safe_error(exc)})"
    write_json(run_dir / "ads.json", {**stored, "status": "ok", "reader": reader, "fetched_at": iso(now_msk()), "items": items})
    sync(items, reader=reader)
    return items, reader


def adapt_slot(run_dir: Path, plan: dict, ads: list, conn) -> tuple[dict, str]:
    """Если пост попадает в рекламную паузу или прямо перед рекламой — переносим на ближайший свободный слот."""
    now = now_msk()
    publish_at = parse_iso(plan["publish_at"])
    mode = delivery_mode(now, publish_at, plan["reason"], ads)
    moment = now if mode == "send" else publish_at
    why = conflict(moment, ads)
    if not why:
        return plan, ""
    taken = {item for item in occupied_slots(conn) if item.replace(microsecond=0) != publish_at.replace(microsecond=0)}
    found = relocate(moment, ads, taken, now)
    if not found:
        return plan, why if why == "blackout" else ""
    new, reason = found
    move_slot(conn, publish_at, new)
    updated = {**plan, "publish_at": iso(new), "reason": reason, "replanned_from": plan["publish_at"], "replan_why": why}
    write_json(run_dir / "slot-plan.json", updated)
    return updated, ""


def main() -> int:
    load_dotenv()
    if len(sys.argv) != 3 or sys.argv[1] != "--run-dir":
        print("usage: publish.py --run-dir <dir>")
        return 1
    run_dir = run_dir_from(sys.argv[2])
    result_path = run_dir / "publish-result.json"
    if result_path.exists():
        previous = read_json(result_path)
        if previous.get("status") in {"sent", "scheduled", "queued"} and (previous.get("message_id") or previous.get("status") == "queued"):
            print(f"already_published message_id={previous.get('message_id', '')} status={previous['status']}")
            return 0
    critic = read_json(run_dir / "critic.json")
    machine = read_json(run_dir / "machine.json")
    if critic.get("verdict") != "PASS" or machine.get("status") != "PASS":
        print("REFUSE publish before critic and machine PASS")
        return 1
    caption = read_json(run_dir / "caption.json")
    design_path = run_dir / "design.json"
    review_path = run_dir / "photo-review.json"
    if not design_path.exists() or not review_path.exists():
        print("REFUSE publish without design and photo review")
        return 1
    design = read_json(design_path)
    review = read_json(review_path)
    if design.get("status") != "ok" or not design.get("file") or review.get("verdict") != "PASS":
        print("REFUSE publish before design and photo review PASS")
        return 1
    story = read_json(run_dir / "story.json")
    context = read_json(run_dir / "context.json")
    conn = connect(repo_root() / "memory" / "news.db")
    ads, reader = fresh_ads(run_dir)
    plan, blocked = adapt_slot(run_dir, read_json(run_dir / "slot-plan.json"), ads, conn)
    publish_at = parse_iso(plan["publish_at"])
    if blocked:
        set_slot_status(conn, publish_at, "failed", context["run_id"])
        write_json(result_path, {"status": "abort_blackout_no_slot", "publish_at": iso(publish_at), "ads_reader": reader})
        print("abort_blackout_no_slot")
        return 1
    now = now_msk()
    mode = delivery_mode(now, publish_at, plan["reason"], ads)
    if plan.get("replan_why") and publish_at - now > SCHEDULE_BUFFER:
        mode = "schedule"
    if mode == "wait_then_send":
        delay = (publish_at - now).total_seconds()
        if 0 < delay <= 25:
            time.sleep(delay)
        now = now_msk()
        mode = delivery_mode(now, publish_at, plan["reason"], ads)
        if mode == "wait_then_send":
            mode = "abort_too_early"
    if mode.startswith("abort"):
        set_slot_status(conn, publish_at, "failed", context["run_id"])
        write_json(result_path, {"status": mode, "publish_at": iso(publish_at)})
        print(mode)
        return 1
    allow = os.environ.get("PUBLISH_ALLOW", "no").strip().lower() == "yes"
    backend = os.environ.get("PUBLISH_BACKEND", "bot").strip() or "bot"
    result = {
        "status": "dry_run" if not allow else mode,
        "publish_at": iso(publish_at),
        "reason": plan["reason"],
        "mode": mode,
        "backend": backend,
        "ads_reader": reader,
    }
    if plan.get("replanned_from"):
        result["replanned_from"] = plan["replanned_from"]
    if not allow:
        set_slot_status(conn, publish_at, "skipped", context["run_id"])
        write_json(result_path, result)
        print("dry_run")
        return 0
    photo_path = run_dir / design["file"]
    if not photo_path.exists():
        print("REFUSE designed image is missing")
        return 1
    if not reserve_story(conn, story):
        result.update({"status": "duplicate", "detail": "story URL is already reserved or published"})
        write_json(result_path, result)
        print("REFUSE duplicate story")
        return 1
    if mode == "schedule" and backend != "user":
        delay = (publish_at - now_msk()).total_seconds()
        if delay > outbox.max_wait_seconds():
            outbox.enqueue(relative(run_dir), publish_at, plan["reason"], story["url"])
            set_slot_status(conn, publish_at, "queued", context["run_id"])
            remember_story(conn, story, "queued")
            result.update({"status": "queued", "via": "outbox"})
            write_json(result_path, result)
            print(f"queued publish_at={iso(publish_at)}")
            return 0
        time.sleep(max(0.0, delay))
        mode = "send"
    try:
        if backend == "user":
            sent = send_user(
                os.environ["NEWS_CHANNEL_ID"],
                photo_path,
                caption["plain"],
                caption["entities"],
                publish_at if mode == "schedule" else None,
            )
            message_id = str(getattr(sent, "id", ""))
        else:
            sent = send_bot(os.environ["NEWS_CHANNEL_ID"], photo_path, caption["html"])
            message_id = str(sent.get("message_id", ""))
    except Exception as exc:  # noqa: BLE001
        release_story_reservation(conn, story)
        set_slot_status(conn, publish_at, "failed", context["run_id"])
        result["status"] = "error"
        result["detail"] = safe_error(exc)
        write_json(result_path, result)
        print(f"ERROR {result['detail']}")
        return 1
    status = "scheduled" if mode == "schedule" else "sent"
    result.update({"status": status, "message_id": message_id, "mode": mode})
    write_json(result_path, result)
    set_slot_status(conn, publish_at, status, context["run_id"], message_id)
    remember_story(conn, story, status)
    print(f"{status} message_id={message_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
