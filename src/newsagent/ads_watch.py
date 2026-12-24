"""Реакция на канал рекламы: новое или исправленное расписание сразу переставляет уже готовые посты."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

from newsagent import outbox
from newsagent.telegram_ids import private_id
from newsagent.ads import select_ad_entries
from newsagent.channels import load_messages, normalize_messages
from newsagent.checks import critic_approved, freshness_issue, machine_check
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
from newsagent.runtime import publication_allowed, channel_env, memory_dir, file_lock, iso, now_msk, parse_iso, read_json, repo_root, write_json
from newsagent.schedule import SCHEDULE_BUFFER, in_blackout, overwrite_minutes
from newsagent.sender import reschedule_user, safe_error, send_bot, user_ready


def state_path() -> Path:
    return memory_dir(repo_root()) / "ads-state.json"


def _stored(item: dict, *, keep_source: bool = False) -> dict:
    row = {"time": item["time"] if isinstance(item["time"], str) else iso(item["time"]), "kind": item.get("kind", "regular")}
    for key in ("hold_min", "cover"):
        if item.get(key):
            row[key] = item[key]
    if keep_source:
        row.update({key: item[key] for key in ("source_id", "source_day", "source_at") if key in item})
    return row


def fingerprint(items: list[dict]) -> str:
    rows = [_stored(item) for item in items]
    return hashlib.sha256(json.dumps(sorted(rows, key=lambda row: row["time"]), ensure_ascii=False).encode()).hexdigest()[:16]


def read_state() -> dict:
    path = state_path()
    return read_json(path) if path.exists() else {}


def current_ads() -> tuple[list[dict], str]:
    channel = channel_env("ADS_CHANNEL")
    if not channel:
        raise RuntimeError("ADS_CHANNEL is missing")
    messages, reader = load_messages(channel)
    return select_ad_entries(normalize_messages(messages), keep_source=True), reader


def adopt_channel(now: datetime | None = None, *, include_posts: bool = False) -> dict:
    """Отложка и сегодняшняя лента канала новостей → слоты news.db. Без Telethon — пропуск."""
    from newsagent.telegram_user import channel_posts

    chat = channel_env("NEWS_CHANNEL_ID")
    if not chat or not user_ready():
        return {"status": "skipped", "why": "нет Telethon-сессии или NEWS_CHANNEL_ID"}
    now = now or now_msk()
    posts = channel_posts(chat, hours=30)
    scheduled = [(int(post["id"]), post["date"]) for post in posts if post["scheduled"]]
    sent = [
        post["date"] for post in posts if not post["scheduled"] and post["date"].astimezone(now.tzinfo).date() == now.date()
    ]
    conn = connect(memory_dir(repo_root()) / "news.db")
    result = {"status": "ok", **adopt_channel_slots(conn, scheduled, sent, now)}
    if include_posts:
        # Только для сверки внутри процесса. Тексты не попадают в отчёт и журнал.
        result["posts"] = posts
    return result


def _run_dir(run_id: str) -> Path:
    return memory_dir(repo_root()) / "runs" / run_id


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
        _write_result(run_dir, {"status": "skipped", "detail": why})
    return f"перенос: {why}; отложка из паузы удалена, слот свободен"


def _stale_after_move(row: dict, new: datetime) -> str:
    run_id = row.get("run_id")
    if not run_id or run_id == "telegram":
        return ""
    folder = _run_dir(run_id)
    if not (folder / "story.json").is_file():
        return ""
    story = read_json(folder / "story.json")
    design = read_json(folder / "design.json") if (folder / "design.json").is_file() else {}
    caption = read_json(folder / "caption.json") if (folder / "caption.json").is_file() else {}
    return freshness_issue(story, new, caption.get("plain") or "", design)


def mover(conn, chat: str):
    def move(row: dict, new: datetime) -> tuple[bool, str]:
        old = row["publish_at"]
        if row["status"] == "queued":
            if not outbox.reschedule(old, new):
                return False, "в очереди бота нет такого поста"
        elif row["status"] == "scheduled":
            if not chat:
                return False, "не указан адрес канала для переноса"
            if not publication_allowed():
                return False, "dry_run: отложка в Telegram не изменена"
            if not row.get("message_id"):
                return False, "у отложенного поста нет message_id"
            if not user_ready():
                return False, "перенос отложки требует Telethon-сессию (PUBLISH_BACKEND=user)"
            stale = _stale_after_move(row, new)
            if stale:
                return False, _drop_blocked(conn, chat, row, f"к новой минуте новость устареет ({stale})")
            try:
                reschedule_user(chat, int(row["message_id"]), new)
            except Exception as exc:  # noqa: BLE001
                # Ответ мог потеряться после успешной правки. Сначала проверяем именно эту отложку.
                from newsagent.telegram_user import channel_posts
                try:
                    posts = channel_posts(chat)
                except Exception as check_exc:
                    return False, f"перенос не подтверждён: {safe_error(exc)}. Нужна сверка: {safe_error(check_exc)}"
                actual = next((post["date"] for post in posts if post["scheduled"]
                               and str(post["id"]) == str(row["message_id"])), None)
                if actual is None:
                    return False, "после переноса отложка не найдена, нужна сверка"
                actual = actual.replace(second=0, microsecond=0)
                if actual == old:
                    return False, _drop_blocked(conn, chat, row, safe_error(exc))
                if actual != new:
                    return False, f"время отложки изменилось на {iso(actual)}, нужна сверка"
        else:
            return False, f"статус {row['status']} не переносится"
        move_slot(conn, old, new)
        if row.get("run_id"):
            _note_move(row["run_id"], old, new, "replan")
        return True, ""

    return move


def sync(items: list[dict], *, reader: str = "", now: datetime | None = None, force: bool = False) -> dict:
    """Запоминает расписание рекламы; если оно изменилось — переставляет посты, которые уже ждут выхода."""
    with file_lock(memory_dir(repo_root()) / "replan.lock"):
        return _sync(items, reader, now or now_msk(), force)


def _sync(items: list[dict], reader: str, now: datetime, force: bool) -> dict:
    day_path = state_path().with_name("day-ads.json")
    day = read_json(day_path) if day_path.exists() else {}
    if reader == "day-ads" and "items" in day:
        items = day["items"]
    state = read_state()
    digest = fingerprint(items)
    changed = digest != state.get("fingerprint")
    payload = {
        "fingerprint": digest,
        "items": [_stored(item, keep_source=True) for item in items],
        "reader": reader,
        "checked_at": iso(now),
        "changed_at": iso(now) if changed else state.get("changed_at", iso(now)),
    }
    write_json(state_path(), payload)
    # Демон, вебхук и пакетный выпуск читают одну и ту же сетку до отправки.
    if day.get("items") != payload["items"]:
        write_json(day_path, {"status": "ok", "reader": reader, "fetched_at": iso(now),
                              "items": payload["items"], "slots": [ad["time"] for ad in payload["items"]]})
    if not (changed or force or state.get("retry_moves")):
        return {"changed": False, "moves": []}
    conn = connect(memory_dir(repo_root()) / "news.db")
    chat = channel_env("NEWS_CHANNEL_ID")
    actions = replan_pending(pending_slots(conn, now), items, occupied_slots(conn), now, mover(conn, chat))
    log = [
        {
            **action,
            "from": iso(action["from"]),
            "to": iso(action["to"]) if action.get("to") else None,
        }
        for action in actions
    ]
    if any(row["status"] == "failed" for row in log):
        write_json(state_path(), {**payload, "retry_moves": True})
    if log:
        history_path = memory_dir(repo_root()) / "replan-log.json"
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
    conn = connect(memory_dir(repo_root()) / "news.db")
    publish_at = parse_iso(entry["publish_at"])
    result_path = run_dir / "publish-result.json"
    previous = read_json(result_path) if result_path.exists() else {}
    if previous.get("status") in {"sent", "scheduled", "delivery_unknown"}:
        return previous["status"], str(previous.get("message_id") or "нужна сверка")
    owner = conn.execute("SELECT run_id, status FROM slots WHERE publish_at = ?", (iso(publish_at),)).fetchone()
    if not owner or owner["run_id"] != run_dir.name or owner["status"] != "queued":
        return "failed", "слот больше не принадлежит этой очереди"
    try:
        if not publication_allowed() or not critic_approved(run_dir):
            raise ValueError("нет разрешения или вердикта критика на эту версию")
        plan = read_json(run_dir / "slot-plan.json")
        story = read_json(run_dir / "story.json")
        caption = read_json(run_dir / "caption.json")
        design = read_json(run_dir / "design.json")
        current = machine_check(run_dir)
        if current["status"] != "PASS" or current.get("caption") != caption:
            raise ValueError("пост не прошёл повторную проверку")
        if parse_iso(plan["publish_at"]) != publish_at or story["url"] != entry["url"]:
            raise ValueError("изменился сюжет или слот")
        chat = channel_env("NEWS_CHANNEL_ID")
        if not chat:
            raise ValueError("не указан адрес канала для отправки")
        now = now_msk()
        ads = read_state().get("items") or []
        if not timedelta() <= now - publish_at <= SCHEDULE_BUFFER or in_blackout(now, ads) or in_blackout(publish_at, ads):
            raise ValueError("минута пропущена или занята рекламой")
        if plan.get("reason") in {"ad_overwrite", "broadcast_overwrite"} and publish_at not in overwrite_minutes(ads):
            raise ValueError("перебитие отменено")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        detail = safe_error(exc)
        set_slot_status(conn, publish_at, "failed", run_dir.name)
        _write_result(run_dir, {"status": "error", "detail": detail, "publish_at": entry["publish_at"]})
        return "failed", detail

    _write_result(run_dir, {"status": "delivery_unknown", "publish_at": entry["publish_at"], "backend": "bot", "via": "outbox"})
    set_slot_status(conn, publish_at, "delivery_unknown", run_dir.name)
    try:
        sent = send_bot(chat, run_dir / design["file"], caption["html"])
        message_id = str(sent.get("message_id") or "")
        if not message_id:
            raise ValueError("нет идентификатора сообщения")
    except Exception as exc:  # noqa: BLE001
        detail = safe_error(exc)
        _write_result(run_dir, {"status": "delivery_unknown", "detail": detail})
        return "delivery_unknown", detail
    set_slot_status(conn, publish_at, "sent", run_dir.name, message_id)
    remember_story(conn, story, "sent")
    _write_result(run_dir, {"status": "sent", "message_id": message_id, "publish_at": entry["publish_at"], "backend": "bot", "via": "outbox"})
    return "sent", message_id


def _write_result(run_dir: Path, update: dict) -> None:
    path = run_dir / "publish-result.json"
    payload = read_json(path) if path.exists() else {}
    payload.update(update)
    write_json(path, payload)


def _blocked(now: datetime) -> bool:
    state = read_state()
    return "items" not in state or in_blackout(now, state["items"])


def flush_outbox(lead_seconds: float = 0) -> list[dict]:
    """Пересчёт до захвата outbox.lock, иначе перенос очереди ждёт собственную блокировку."""
    if not publication_allowed() or not outbox.queued_runs():
        return []
    if cached_ads() is None:
        try:
            ads, reader = current_ads()
        except Exception:  # noqa: BLE001
            if private_id(channel_env("ADS_CHANNEL")) or "items" not in read_state():
                return []
        else:
            sync(ads, reader=reader)
    results = outbox.dispatch(now_msk, _send_entry, lead_seconds=lead_seconds, blocked=_blocked)
    for item in results:
        if item["status"] == "missed":
            conn = connect(memory_dir(repo_root()) / "news.db")
            run_dir = repo_root() / item["run_dir"]
            run_id = run_dir.name
            previous = run_dir / "publish-result.json"
            if previous.exists() and read_json(previous).get("status") in {"sent", "scheduled", "delivery_unknown"}:
                continue
            set_slot_status(conn, parse_iso(item["publish_at"]), "failed", run_id)
            if (run_dir / "story.json").exists():
                forget_story(conn, read_json(run_dir / "story.json"))
    return results
