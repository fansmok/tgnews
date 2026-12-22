"""Реакция на канал рекламы: новое или исправленное расписание сразу переставляет уже готовые посты."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from datetime import datetime, timedelta
from pathlib import Path

from newsagent import outbox
from newsagent.ads import select_ad_entries
from newsagent.channels import load_messages, normalize_messages
from newsagent.memory import (
    adopt_channel_slots,
    connect,
    forget_story,
    move_slot,
    occupied_slots,
    pending_slots,
    remember_story,
    set_slot_status,
)
from newsagent.replan import replan_pending
from newsagent.runtime import iso, now_msk, parse_iso, read_json, repo_root, write_json
from newsagent.schedule import in_blackout
from newsagent.sender import reschedule_user, safe_error, send_bot, user_ready


def state_path() -> Path:
    return repo_root() / "memory" / "ads-state.json"


def _stored(item: dict) -> dict:
    row = {"time": item["time"] if isinstance(item["time"], str) else iso(item["time"]), "kind": item.get("kind", "regular")}
    for key in ("hold_min", "cover"):
        if item.get(key):
            row[key] = item[key]
    return row


def fingerprint(items: list[dict]) -> str:
    rows = [_stored(item) for item in items]
    return hashlib.sha256(json.dumps(sorted(rows, key=lambda row: row["time"]), ensure_ascii=False).encode()).hexdigest()[:16]


def read_state() -> dict:
    path = state_path()
    return read_json(path) if path.exists() else {}


def current_ads() -> tuple[list[dict], str]:
    channel = os.environ.get("ADS_CHANNEL", "").strip()
    if not channel:
        raise RuntimeError("ADS_CHANNEL is missing")
    messages, reader = load_messages(channel)
    return select_ad_entries(normalize_messages(messages)), reader


def adopt_channel(now: datetime | None = None) -> dict:
    """Отложка и сегодняшняя лента канала новостей → слоты news.db. Без Telethon — пропуск."""
    from newsagent.telegram_user import channel_posts

    chat = os.environ.get("NEWS_CHANNEL_ID", "").strip()
    if not chat or not user_ready():
        return {"status": "skipped", "why": "нет Telethon-сессии или NEWS_CHANNEL_ID"}
    now = now or now_msk()
    posts = channel_posts(chat, hours=30)
    scheduled = [(int(post["id"]), post["date"]) for post in posts if post["scheduled"]]
    sent = [
        post["date"] for post in posts if not post["scheduled"] and post["date"].astimezone(now.tzinfo).date() == now.date()
    ]
    conn = connect(repo_root() / "memory" / "news.db")
    return {"status": "ok", **adopt_channel_slots(conn, scheduled, sent, now)}


def _run_dir(run_id: str) -> Path:
    return repo_root() / "memory" / "runs" / run_id


def _note_move(run_id: str, old: datetime, new: datetime, reason: str) -> None:
    run_dir = _run_dir(run_id)
    for name in ("publish-result.json", "slot-plan.json"):
        path = run_dir / name
        if not path.exists():
            continue
        payload = read_json(path)
        payload.setdefault("replanned_from", payload.get("publish_at") or iso(old))
        payload["publish_at"] = iso(new)
        if name == "slot-plan.json":
            payload["reason"] = reason
        write_json(path, payload)


def _drop_blocked(conn, chat: str, row: dict, why: str) -> str:
    """Перенос не удался: пост не должен выйти в рекламную паузу. Отложка снимается, слот свободен для нового поста."""
    from newsagent.telegram_user import delete_messages

    try:
        delete_messages(chat, [int(row["message_id"])], scheduled=True)
    except Exception as exc:  # noqa: BLE001
        return f"перенос: {why}; удалить отложку тоже не вышло: {safe_error(exc)} — ПОСТ ВЫЙДЕТ В ПАУЗУ"
    set_slot_status(conn, row["publish_at"], "skipped", row.get("run_id") or "")
    run_dir = _run_dir(row.get("run_id") or "")
    if row.get("run_id") and (run_dir / "story.json").exists():
        forget_story(conn, read_json(run_dir / "story.json"))
    return f"перенос: {why}; отложка из паузы удалена, слот свободен"


def mover(conn, chat: str):
    def move(row: dict, new: datetime) -> tuple[bool, str]:
        old = row["publish_at"]
        if row["status"] == "queued":
            if not outbox.reschedule(old, new):
                return False, "в очереди бота нет такого поста"
        elif row["status"] == "scheduled":
            if os.environ.get("PUBLISH_ALLOW", "").strip().lower() != "yes":
                return False, "dry_run: отложка в Telegram не изменена"
            if not row.get("message_id"):
                return False, "у отложенного поста нет message_id"
            if not user_ready():
                return False, "перенос отложки требует Telethon-сессию (PUBLISH_BACKEND=user)"
            try:
                reschedule_user(chat, int(row["message_id"]), new)
            except Exception as exc:  # noqa: BLE001
                return False, _drop_blocked(conn, chat, row, safe_error(exc))
        else:
            return False, f"статус {row['status']} не переносится"
        move_slot(conn, old, new)
        if row.get("run_id"):
            _note_move(row["run_id"], old, new, "replan")
        return True, ""

    return move


def sync(items: list[dict], *, reader: str = "", now: datetime | None = None, force: bool = False) -> dict:
    """Запоминает расписание рекламы; если оно изменилось — переставляет посты, которые уже ждут выхода."""
    now = now or now_msk()
    state = read_state()
    digest = fingerprint(items)
    changed = digest != state.get("fingerprint")
    payload = {
        "fingerprint": digest,
        "items": [_stored(item) for item in items],
        "reader": reader,
        "checked_at": iso(now),
        "changed_at": iso(now) if changed else state.get("changed_at", iso(now)),
    }
    write_json(state_path(), payload)
    if not (changed or force):
        return {"changed": False, "moves": []}
    conn = connect(repo_root() / "memory" / "news.db")
    chat = os.environ.get("NEWS_CHANNEL_ID", "")
    lock_path = repo_root() / "memory" / "replan.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock:
        # Утро и вебхук могут идти одновременно: одну отложку двигает только один пересчёт.
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            actions = replan_pending(
                pending_slots(conn, now + timedelta(seconds=60)), items, occupied_slots(conn), now, mover(conn, chat)
            )
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    log = [
        {
            **action,
            "from": iso(action["from"]),
            "to": iso(action["to"]) if action.get("to") else None,
        }
        for action in actions
    ]
    if log:
        history_path = repo_root() / "memory" / "replan-log.json"
        history = read_json(history_path).get("moves", []) if history_path.exists() else []
        write_json(history_path, {"moves": (history + [{**row, "at": iso(now)} for row in log])[-100:]})
    return {"changed": changed, "moves": log}


def cached_ads(max_age: timedelta = timedelta(minutes=3)) -> list[dict] | None:
    state = read_state()
    if not state.get("checked_at"):
        return None
    if now_msk() - parse_iso(state["checked_at"]) > max_age:
        return None
    return state.get("items") or []


def _send_entry(entry: dict) -> tuple[str, str]:
    run_dir = repo_root() / entry["run_dir"] if not Path(entry["run_dir"]).is_absolute() else Path(entry["run_dir"])
    conn = connect(repo_root() / "memory" / "news.db")
    publish_at = parse_iso(entry["publish_at"])
    context = read_json(run_dir / "context.json") if (run_dir / "context.json").exists() else {"run_id": run_dir.name}
    story = read_json(run_dir / "story.json")
    try:
        caption = read_json(run_dir / "caption.json")
        design = read_json(run_dir / "design.json")
        sent = send_bot(os.environ["NEWS_CHANNEL_ID"], run_dir / design["file"], caption["html"])
    except Exception as exc:  # noqa: BLE001
        detail = safe_error(exc)
        set_slot_status(conn, publish_at, "failed", context["run_id"])
        forget_story(conn, story)
        _write_result(run_dir, {"status": "error", "detail": detail, "publish_at": entry["publish_at"]})
        return "failed", detail
    message_id = str(sent.get("message_id", ""))
    set_slot_status(conn, publish_at, "sent", context["run_id"], message_id)
    remember_story(conn, story, "sent")
    _write_result(run_dir, {"status": "sent", "message_id": message_id, "publish_at": entry["publish_at"], "backend": "bot", "via": "outbox"})
    return "sent", message_id


def _write_result(run_dir: Path, update: dict) -> None:
    path = run_dir / "publish-result.json"
    payload = read_json(path) if path.exists() else {}
    payload.update(update)
    write_json(path, payload)


def _blocked(now: datetime) -> bool:
    ads = cached_ads()
    if ads is None:
        try:
            ads, reader = current_ads()
            sync(ads, reader=reader)
        except Exception:  # noqa: BLE001
            ads = read_state().get("items") or []
    return in_blackout(now, ads)


def flush_outbox(lead_seconds: float = 0) -> list[dict]:
    """Отправка из очереди бота: ровно в минуту, с повторной проверкой рекламной паузы."""
    if os.environ.get("PUBLISH_ALLOW", "").strip().lower() != "yes":
        return []
    results = outbox.dispatch(now_msk, _send_entry, lead_seconds=lead_seconds, blocked=_blocked)
    for item in results:
        if item["status"] == "missed":
            conn = connect(repo_root() / "memory" / "news.db")
            run_dir = repo_root() / item["run_dir"]
            run_id = run_dir.name
            set_slot_status(conn, parse_iso(item["publish_at"]), "failed", run_id)
            if (run_dir / "story.json").exists():
                forget_story(conn, read_json(run_dir / "story.json"))
    return results
