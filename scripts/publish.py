#!/usr/bin/env python3
from __future__ import annotations

import json
import mimetypes
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.memory import (  # noqa: E402
    connect,
    is_duplicate,
    post_duplicate,
    release_story_reservation,
    remember_story,
    reserve_story,
    set_slot_status,
)
from newsagent.runtime import iso, load_dotenv, now_msk, parse_iso, read_json, repo_root, write_json  # noqa: E402
from newsagent.schedule import OVERWRITE_MERGE, SCHEDULE_BUFFER, delivery_mode, immediate_send_block, in_blackout  # noqa: E402

MSK = __import__("zoneinfo").ZoneInfo("Europe/Moscow")

PUBLISH_ATTEMPTS = 3
PUBLISH_RETRY_DELAY_SEC = 2
SCHEDULE_TOLERANCE_SEC = 120
# Пост, чья минута прошла давно, уже попадёт в чужое окно или под чужую рекламу.
MAX_LATE = timedelta(minutes=30)


def run_dir_from(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else repo_root() / path


def mime_of(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def safe_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Telegram HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.RequestError):
        return f"Telegram request failed: {exc.__class__.__name__}"
    text = str(exc)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if token:
        text = text.replace(token, "[redacted]")
    return text[:500]


def transient_publish_error(exc: Exception) -> bool:
    if isinstance(exc, httpx.TimeoutException | httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {429} or exc.response.status_code >= 500
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    lowered = str(exc).lower()
    return any(
        needle in lowered
        for needle in (
            "server closed the connection",
            "connection reset",
            "connection aborted",
            "incompleteread",
        )
    )


def send_with_retries(send):
    last: Exception | None = None
    for attempt in range(PUBLISH_ATTEMPTS):
        try:
            return send()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt >= PUBLISH_ATTEMPTS - 1 or not transient_publish_error(exc):
                raise
            time.sleep(PUBLISH_RETRY_DELAY_SEC * (attempt + 1))
    raise last or RuntimeError("publish failed")


def resolve_mode(plan: dict, publish_at, reason: str, ad_times: list, now) -> str:
    mode = delivery_mode(now, publish_at, reason, ad_times)
    if plan.get("batch_defer") and publish_at > now:
        return "schedule"
    if publish_at > now + SCHEDULE_BUFFER and mode == "send":
        return "schedule"
    return mode


def has_custom_emoji(caption: dict) -> bool:
    return any(item.get("type") == "custom_emoji" for item in caption.get("entities") or [])


def message_timestamp(sent) -> int:
    if isinstance(sent, dict):
        value = sent.get("date") or 0
        return int(value.timestamp()) if isinstance(value, datetime) else int(value)
    moment = getattr(sent, "date", None)
    if isinstance(moment, datetime):
        return int(moment.timestamp())
    return 0


def schedule_matches(message_ts: int, publish_at: datetime) -> bool:
    if not message_ts:
        return False
    expected = int(publish_at.timestamp())
    return abs(message_ts - expected) <= SCHEDULE_TOLERANCE_SEC


def same_post(plain: str, other: str) -> bool:
    """Тот же готовый пост: общий заголовок или те же первые символы подписи."""
    left = plain or ""
    right = other or ""
    if left[:80] and left[:80] == right[:80]:
        return True
    return post_duplicate(first_line(left), first_line(right)) in {"post_title", "post_words"}


def minute_owner(posts: list[dict], publish_at: datetime) -> dict | None:
    """Самое раннее отложенное сообщение на эту минуту. Его и оставляем."""
    found = [
        post
        for post in posts
        if post.get("scheduled") and schedule_matches(message_timestamp(post), publish_at)
    ]
    if not found:
        return None
    return min(found, key=lambda post: int(post["id"]))


def classify_extra(our_id: int, plain: str, publish_at: datetime, posts: list[dict]) -> tuple[str, list[int], str]:
    """Что сделать с только что поставленной отложкой.

    Одна минута — одно сообщение. Тот же заголовок второй раз тоже лишний.
    Возвращает действие, id и текст оставленного поста.
    """
    ours = int(our_id)
    minute = [
        post
        for post in posts
        if post.get("scheduled") and schedule_matches(message_timestamp(post), publish_at)
    ]
    others = [post for post in minute if int(post["id"]) != ours]
    if others:
        visible = others + [post for post in minute if int(post["id"]) == ours]
        keep = min(visible, key=lambda post: int(post["id"]))
        if int(keep["id"]) != ours:
            return "drop_self_minute", [int(keep["id"])], keep.get("text") or ""
        extras = [int(post["id"]) for post in visible if int(post["id"]) != ours]
        return "drop_others", extras, ""
    for post in posts:
        pid = int(post["id"])
        if pid == ours:
            continue
        if not same_post(plain, post.get("text") or ""):
            continue
        if post.get("scheduled") and ours < pid:
            return "drop_others", [pid], ""
        return "drop_self_story", [pid], post.get("text") or ""
    return "keep", [], ""


def mark_scheduled(result, result_path, conn, publish_at, run_id, story, message_id, backend, detail, remember: bool) -> int:
    result.update(
        {
            "status": "scheduled",
            "message_id": str(message_id),
            "backend": backend,
            "detail": detail,
        }
    )
    write_json(result_path, result)
    set_slot_status(conn, publish_at, "scheduled", run_id, str(message_id))
    if remember:
        remember_story(conn, story, "scheduled")
    print(f"scheduled message_id={message_id} ({detail})")
    return 0


def collapse_scheduled_copy(chat: str, our_id: int, plain: str, publish_at: datetime) -> tuple[str, list[int], str]:
    """После отправки оставляет одно сообщение на минуту и один экземпляр заголовка."""
    from newsagent.telegram_user import channel_posts

    action, ids, text = "keep", [], ""
    for attempt in range(3):
        posts = channel_posts(chat)
        action, ids, text = classify_extra(int(our_id), plain, publish_at, posts)
        if action != "keep":
            break
        if attempt < 2:
            time.sleep(2)
    if action == "drop_others":
        for extra in ids:
            try:
                delete_user_message(chat, str(extra), scheduled=True)
            except Exception:  # noqa: BLE001
                pass
        return "keep", [], ""
    if action.startswith("drop_self"):
        try:
            delete_user_message(chat, str(our_id), scheduled=True)
        except Exception:  # noqa: BLE001
            pass
    return action, ids, text


def delete_bot_message(chat: str, message_id: str) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    httpx.post(
        f"https://api.telegram.org/bot{token}/deleteMessage",
        data={"chat_id": chat, "message_id": message_id},
        timeout=30,
    ).raise_for_status()


def send_bot(
    chat: str,
    photo: Path,
    *,
    html_caption: str,
    plain_caption: str,
    entities: list[dict],
    schedule_at: int | None,
) -> dict:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    data = {"chat_id": chat}
    params = {}
    if entities:
        data["caption"] = plain_caption
        data["caption_entities"] = json.dumps(entities, ensure_ascii=False)
    else:
        data["caption"] = html_caption
        data["parse_mode"] = "HTML"
    if schedule_at:
        stamp = str(int(schedule_at))
        data["schedule_date"] = stamp
        params["schedule_date"] = stamp
    with photo.open("rb") as handle:
        response = httpx.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            params=params,
            data=data,
            files={"photo": (photo.name, handle, mime_of(photo))},
            timeout=60,
        )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description") or "sendPhoto failed")
    return payload["result"]


def send_user(chat: str, photo: Path, plain: str, entities: list[dict], schedule_at):
    from newsagent.telegram_user import send_photo

    return send_photo(chat, str(photo), plain, entities, schedule_at)


def find_user_scheduled(chat: str, plain: str, publish_at: datetime):
    """Ищет уже стоящий в отложке пост: send мог дойти, а ответ — потеряться."""
    from newsagent.telegram_user import scheduled_messages

    head = plain[:80]
    for message in scheduled_messages(chat):
        if (message.message or "")[:80] == head and schedule_matches(message_timestamp(message), publish_at):
            return message
    return None


def first_line(text: str) -> str:
    return (text or "").strip().split("\n", 1)[0]


def channel_clash(chat: str, plain: str, publish_at: datetime, *, live: bool = False) -> str:
    """Тот же сюжет уже в ленте или в отложке канала (кроме этого же поста в своём слоте)."""
    from newsagent.memory import post_duplicate
    from newsagent.telegram_user import channel_posts

    title = first_line(plain)
    head = plain[:80]
    now = now_msk()
    for post in channel_posts(chat):
        if live and not post["scheduled"]:
            when = post["date"].astimezone(MSK)
            if timedelta(0) <= now - when < OVERWRITE_MERGE:
                return "too_close"
        own = post["scheduled"] and post["text"][:80] == head
        if own and schedule_matches(message_timestamp(post), publish_at):
            continue
        reason = post_duplicate(title, first_line(post["text"]))
        if not reason:
            from newsagent.memory import _post_clubs, _same_person, person_skeletons

            # Заголовок дубля может не повторять фамилию: она остаётся в абзаце.
            if (_post_clubs(plain) & _post_clubs(post["text"])) and _same_person(
                person_skeletons(plain), person_skeletons(post["text"])
            ):
                reason = "post_player"
        if reason == "post_player" and post["date"].astimezone(MSK).date() != publish_at.astimezone(MSK).date():
            continue
        if reason:
            where = "scheduled" if post["scheduled"] else "feed"
            return f"channel:{reason}:{where}:{post['id']}"
    return ""


def delete_user_message(chat: str, message_id: str, scheduled: bool) -> None:
    from newsagent.telegram_user import delete_messages

    delete_messages(chat, [int(message_id)], scheduled=scheduled)


def slot_already_done(conn, publish_at, run_id: str) -> tuple[str, str] | None:
    key = publish_at.astimezone(MSK).replace(microsecond=0).isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT status, message_id, run_id FROM slots WHERE publish_at = ?",
        (key,),
    ).fetchone()
    if not row or row["status"] not in {"scheduled", "sent"} or not row["message_id"]:
        return None
    if row["run_id"] == run_id:
        return row["status"], str(row["message_id"])
    return row["status"], str(row["message_id"])


def main() -> int:
    load_dotenv()
    if len(sys.argv) != 3 or sys.argv[1] != "--run-dir":
        print("usage: publish.py --run-dir <dir>")
        return 1
    run_dir = run_dir_from(sys.argv[2])
    result_path = run_dir / "publish-result.json"
    if result_path.exists():
        previous = read_json(result_path)
        if previous.get("status") in {"sent", "scheduled"} and previous.get("message_id"):
            print(f"already_published message_id={previous['message_id']}")
            return 0
    critic = read_json(run_dir / "critic.json")
    machine = read_json(run_dir / "machine.json")
    if critic.get("verdict") != "PASS" or machine.get("status") != "PASS":
        print("REFUSE publish before critic and machine PASS")
        return 1
    plan = read_json(run_dir / "slot-plan.json")
    ads = read_json(run_dir / "ads.json")
    caption = read_json(run_dir / "caption.json")
    photo = read_json(run_dir / "photo.json")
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
    photo = {**photo, "file": design["file"]}
    story = read_json(run_dir / "story.json")
    context = read_json(run_dir / "context.json")
    publish_at = parse_iso(plan["publish_at"])
    ad_times = ads.get("items") or [parse_iso(item) for item in ads.get("slots") or []]
    now = now_msk()
    mode = resolve_mode(plan, publish_at, plan["reason"], ad_times, now)
    if mode == "wait_then_send":
        delay = (publish_at - now).total_seconds()
        if 0 < delay <= 25:
            time.sleep(delay)
        now = now_msk()
        mode = resolve_mode(plan, publish_at, plan["reason"], ad_times, now)
        if mode == "wait_then_send":
            mode = "abort_too_early"
    if mode == "schedule" and in_blackout(publish_at, ad_times):
        mode = "abort_slot_in_pause"
    if mode == "send":
        blocked = immediate_send_block(now, publish_at)
        if blocked:
            mode = blocked
    if now - publish_at > MAX_LATE:
        mode = "abort_too_late"
    if mode.startswith("abort"):
        conn = connect(repo_root() / "memory" / "news.db")
        set_slot_status(conn, publish_at, "failed", context["run_id"])
        write_json(result_path, {"status": mode, "publish_at": iso(publish_at)})
        print(mode)
        return 1
    allow = os.environ.get("PUBLISH_ALLOW", "no").strip().lower() == "yes"
    result = {
        "status": "dry_run" if not allow else mode,
        "publish_at": iso(publish_at),
        "reason": plan["reason"],
        "mode": mode,
    }
    conn = connect(repo_root() / "memory" / "news.db")
    existing = slot_already_done(conn, publish_at, context["run_id"])
    if existing:
        status, message_id = existing
        result.update({"status": status, "message_id": message_id, "detail": "slot_already_occupied"})
        write_json(result_path, result)
        print(f"already_published message_id={message_id}")
        return 0
    if not allow:
        set_slot_status(conn, publish_at, "skipped", context["run_id"])
        write_json(result_path, result)
        print("dry_run")
        return 0
    duplicate, dup_reason = is_duplicate(conn, story, own=True)
    if duplicate:
        set_slot_status(conn, publish_at, "failed", context["run_id"])
        result.update({"status": "duplicate", "detail": f"memory:{dup_reason}"})
        write_json(result_path, result)
        print(f"REFUSE duplicate story ({dup_reason})")
        return 1
    schedule_at = publish_at if mode == "schedule" else None
    if schedule_at and schedule_at <= now:
        print("REFUSE schedule time is in the past")
        return 1
    backend = os.environ.get("PUBLISH_BACKEND", "user").strip() or "user"
    batch_defer = bool(plan.get("batch_defer"))
    premium = has_custom_emoji(caption)
    require_user_schedule = mode == "schedule" or batch_defer
    if require_user_schedule and backend != "user":
        result.update({"status": "error", "detail": "batch schedule requires PUBLISH_BACKEND=user"})
        write_json(result_path, result)
        print("REFUSE schedule requires user backend")
        return 1
    photo_path = run_dir / photo["file"]
    if not photo_path.exists():
        print("REFUSE designed image is missing")
        return 1
    chat = os.environ["NEWS_CHANNEL_ID"]
    if schedule_at is not None and backend == "user":
        sitting = None
        try:
            from newsagent.telegram_user import channel_posts

            sitting = minute_owner(channel_posts(chat), publish_at)
        except Exception:  # noqa: BLE001
            sitting = None
        if sitting is not None:
            return mark_scheduled(
                result,
                result_path,
                conn,
                publish_at,
                context["run_id"],
                story,
                sitting["id"],
                backend,
                "minute_already_taken",
                same_post(caption["plain"], sitting.get("text") or ""),
            )
        try:
            already = find_user_scheduled(chat, caption["plain"], publish_at)
        except Exception:  # noqa: BLE001
            already = None
        if already is not None:
            message_id = str(already.id)
            result.update({"status": "scheduled", "message_id": message_id, "backend": "user", "detail": "recovered"})
            write_json(result_path, result)
            set_slot_status(conn, publish_at, "scheduled", context["run_id"], message_id)
            remember_story(conn, story, "scheduled")
            print(f"scheduled message_id={message_id} (recovered)")
            return 0
    if not reserve_story(conn, story):
        result.update({"status": "duplicate", "detail": "story URL is already reserved or published"})
        write_json(result_path, result)
        print("REFUSE duplicate story")
        return 1
    schedule_dt = schedule_at
    chat = os.environ["NEWS_CHANNEL_ID"]
    sent = None
    message_id = ""
    used_backend = backend
    errors: list[str] = []

    if backend == "user":
        try:
            clash = channel_clash(chat, caption["plain"], publish_at, live=mode == "send")
        except Exception as exc:  # noqa: BLE001
            clash = None
            errors.append(f"channel check: {safe_error(exc)}")
        if clash == "too_close":
            release_story_reservation(conn, story)
            set_slot_status(conn, publish_at, "failed", context["run_id"])
            result.update({"status": "abort_too_close", "detail": "в ленте уже есть пост ближе 15 минут"})
            write_json(result_path, result)
            print("abort_too_close")
            return 1
        if clash:
            release_story_reservation(conn, story)
            set_slot_status(conn, publish_at, "failed", context["run_id"])
            result.update({"status": "duplicate", "detail": clash})
            write_json(result_path, result)
            print(f"REFUSE duplicate story ({clash})")
            return 1

    def fail_publish(detail: str) -> int:
        release_story_reservation(conn, story)
        set_slot_status(conn, publish_at, "failed", context["run_id"])
        result["status"] = "error"
        result["detail"] = detail
        write_json(result_path, result)
        print(f"ERROR {detail}")
        return 1

    if backend == "user" or require_user_schedule:
        try:
            if schedule_dt is not None:
                sent = find_user_scheduled(chat, caption["plain"], publish_at)
            if sent is None:
                sent = send_user(chat, photo_path, caption["plain"], caption["entities"], schedule_dt)
            message_id = str(getattr(sent, "id", ""))
            used_backend = "user"
        except Exception as exc:  # noqa: BLE001
            errors.append(safe_error(exc))
            if schedule_dt is not None:
                try:
                    sent = find_user_scheduled(chat, caption["plain"], publish_at)
                except Exception as lookup_exc:  # noqa: BLE001
                    errors.append(f"lookup: {safe_error(lookup_exc)}")
                if sent is not None:
                    message_id = str(sent.id)
                    used_backend = "user"
            if not message_id and require_user_schedule:
                return fail_publish(
                    "user session required for scheduled posts; bot schedule_date is ignored in channel. "
                    + errors[0]
                )

    if not message_id and not require_user_schedule:
        schedule_stamp = int(schedule_at.timestamp()) if schedule_at else None
        entities = caption.get("entities") or []
        try:
            sent = send_with_retries(
                lambda: send_bot(
                    chat,
                    photo_path,
                    html_caption=caption["html"],
                    plain_caption=caption["plain"],
                    entities=entities if premium else [],
                    schedule_at=schedule_stamp,
                )
            )
            message_id = str(sent.get("message_id", ""))
            used_backend = "bot"
        except Exception as exc:  # noqa: BLE001
            return fail_publish("; ".join(errors + [safe_error(exc)]).strip("; "))

    if not message_id:
        return fail_publish("; ".join(errors) or "publish produced no message_id")

    if mode == "schedule":
        msg_ts = message_timestamp(sent)
        if not schedule_matches(msg_ts, publish_at):
            try:
                if used_backend == "bot":
                    delete_bot_message(chat, message_id)
                else:
                    delete_user_message(chat, message_id, scheduled=False)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"cleanup failed: {safe_error(exc)}")
            return fail_publish(
                "schedule_not_applied: Telegram did not defer the message "
                f"(message_date={msg_ts}, expected≈{int(publish_at.timestamp())}). "
                + "; ".join(errors)
            )

    if mode == "schedule" and used_backend == backend and used_backend != "bot":
        try:
            action, ids, kept_text = collapse_scheduled_copy(chat, int(message_id), caption["plain"], publish_at)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"twin: {safe_error(exc)}")
            action, ids, kept_text = "keep", [], ""
        if action == "drop_self_minute" and ids:
            if not same_post(caption["plain"], kept_text):
                release_story_reservation(conn, story)
            return mark_scheduled(
                result,
                result_path,
                conn,
                publish_at,
                context["run_id"],
                story,
                ids[0],
                used_backend,
                "minute_already_taken",
                same_post(caption["plain"], kept_text),
            )
        if action == "drop_self_story" and ids:
            remember_story(conn, story, "scheduled")
            set_slot_status(conn, publish_at, "failed", context["run_id"])
            result.update({"status": "duplicate", "detail": f"channel:post_title:scheduled:{ids[0]}"})
            write_json(result_path, result)
            print(f"REFUSE duplicate story (channel:post_title:scheduled:{ids[0]})")
            return 1

    status = "scheduled" if mode == "schedule" else "sent"
    result.update(
        {
            "status": status,
            "message_id": message_id,
            "backend": used_backend,
            "detail": errors[0] if errors else "",
        }
    )
    write_json(result_path, result)
    set_slot_status(conn, publish_at, status, context["run_id"], message_id)
    remember_story(conn, story, status)
    print(f"{status} message_id={message_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
