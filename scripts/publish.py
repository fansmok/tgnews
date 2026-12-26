#!/usr/bin/env python3
from __future__ import annotations

import hashlib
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

from newsagent.checks import critic_approved, machine_check, run_matches_profile  # noqa: E402
from newsagent.sender import safe_error  # noqa: E402
from newsagent.memory import (  # noqa: E402
    channel_duplicate,
    connect,
    is_duplicate,
    post_duplicate,
    release_story_reservation,
    remember_story,
    reserve_story,
    set_slot_status,
)
from newsagent.runtime import publication_allowed, channel_env, memory_dir, profile_id, MSK, file_lock, iso, load_dotenv, now_msk, parse_iso, read_json, repo_root, write_json  # noqa: E402
from newsagent.schedule import OVERWRITE_MERGE, SCHEDULE_BUFFER, delivery_mode, in_blackout, overwrite_minutes  # noqa: E402


def run_dir_from(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else repo_root() / path


def mime_of(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def resolve_mode(plan: dict, publish_at, reason: str, ad_times: list, now) -> str:
    if in_blackout(publish_at, ad_times):
        return "abort_slot_in_pause"
    if reason in {"ad_overwrite", "broadcast_overwrite"} and publish_at not in overwrite_minutes(ad_times):
        return "abort_ad_changed"
    if now < publish_at <= now + SCHEDULE_BUFFER:
        # Telegram может отправить слишком близкую отложку сразу.
        return "wait_then_send"
    if now - publish_at > SCHEDULE_BUFFER:
        return "abort_too_late"
    return delivery_mode(now, publish_at, reason, ad_times)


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
    return message_ts // 60 == expected // 60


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
            delete_user_message(chat, str(extra), scheduled=True)
        return "keep", [], ""
    if action.startswith("drop_self"):
        delete_user_message(chat, str(our_id), scheduled=True)
    return action, ids, text


def send_bot(
    chat: str,
    photo: Path,
    *,
    html_caption: str,
    plain_caption: str,
    entities: list[dict],
) -> dict:
    token = channel_env("TELEGRAM_BOT_TOKEN")
    data = {"chat_id": chat}
    if entities:
        data["caption"] = plain_caption
        data["caption_entities"] = json.dumps(entities, ensure_ascii=False)
    else:
        data["caption"] = html_caption
        data["parse_mode"] = "HTML"
    with photo.open("rb") as handle:
        response = httpx.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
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


def first_line(text: str) -> str:
    return (text or "").strip().split("\n", 1)[0]


def channel_clash(posts: list[dict], plain: str, publish_at: datetime, *, live: bool = False) -> str:
    """Тот же сюжет уже в ленте или в отложке канала (кроме этого же поста в своём слоте)."""
    head = plain[:80]
    now = now_msk()
    for post in posts:
        if post["scheduled"] and schedule_matches(message_timestamp(post), publish_at):
            if post["text"][:80] == head or same_post(plain, post.get("text") or ""):
                continue
        when = post["date"].astimezone(MSK)
        if abs(when - publish_at) < OVERWRITE_MERGE or (live and abs(when - now) < OVERWRITE_MERGE):
            return "too_close"
        reason = channel_duplicate(plain, post, publish_at)
        if reason:
            where = "scheduled" if post["scheduled"] else "feed"
            return f"channel:{reason}:{where}:{post['id']}"
    return ""


def delete_user_message(chat: str, message_id: str, scheduled: bool) -> None:
    from newsagent.telegram_user import delete_messages

    delete_messages(chat, [int(message_id)], scheduled=scheduled)


def slot_already_done(conn, publish_at) -> tuple[str, str] | None:
    key = publish_at.astimezone(MSK).replace(second=0, microsecond=0).isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT status, message_id, run_id FROM slots WHERE publish_at = ?",
        (key,),
    ).fetchone()
    if not row or row["status"] not in {"scheduled", "sent", "delivery_unknown", "queued"}:
        return None
    return row["status"], str(row["message_id"])


def slot_preparing_for_run(conn, publish_at, run_id: str) -> bool:
    key = publish_at.astimezone(MSK).replace(second=0, microsecond=0).isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT run_id, status FROM slots WHERE publish_at = ?",
        (key,),
    ).fetchone()
    return bool(row and row["run_id"] == run_id and row["status"] == "preparing")


def main() -> int:
    load_dotenv()
    if len(sys.argv) != 3 or sys.argv[1] != "--run-dir":
        print("usage: publish.py --run-dir <dir>")
        return 1
    run_dir = run_dir_from(sys.argv[2])
    with file_lock(memory_dir(repo_root()) / "publish.lock"):
        return publish(run_dir)


def recover_delivery(run_dir: Path, result: dict) -> int:
    """Сетевой сбой после send. Сверяемся только чтением, никогда не пересылаем вслепую."""
    from newsagent.telegram_user import channel_posts

    path = run_dir / "publish-result.json"
    moment = parse_iso(result["publish_at"])
    chat = channel_env("NEWS_CHANNEL_ID")
    if chat and result.get("backend") == "user" and result.get("channel_hash") == hashlib.sha256(chat.encode()).hexdigest() and critic_approved(run_dir):
        plain = read_json(run_dir / "caption.json")["plain"]
        try:
            posts = channel_posts(chat)
        except Exception as exc:
            result["detail"] = f"recovery: {safe_error(exc)}"
            write_json(path, result)
        else:
            matches = [post for post in posts if post.get("text") == plain
                       and schedule_matches(message_timestamp(post), moment)]
            if len(matches) == 1 and sum(schedule_matches(message_timestamp(p), moment) for p in posts) == 1:
                found = matches[0]
                status = "scheduled" if found["scheduled"] else "sent"
                message_id = str(found["id"])
                conn = connect(memory_dir(repo_root()) / "news.db")
                set_slot_status(conn, moment, status, read_json(run_dir / "context.json")["run_id"], message_id)
                remember_story(conn, read_json(run_dir / "story.json"), status)
                result.update(status=status, message_id=message_id, detail="recovered")
                write_json(path, result)
                print(f"{status} message_id={message_id} (recovered)")
                return 0
    print("delivery_unknown")
    return 1


def latest_ads(run_dir: Path) -> list:
    latest = memory_dir(repo_root()) / "day-ads.json"
    path = latest if latest.exists() else run_dir / "ads.json"
    ads = read_json(path)
    return ads.get("items") or [parse_iso(item) for item in ads.get("slots") or []]


def cover_resume_same_post(
    conn,
    run_dir: Path,
    caption: str,
    publish_at: datetime,
    posts: list[dict],
) -> bool:
    """Минута уже с нашей отложкой — можно догнать обложку до PASS."""
    context = read_json(run_dir / "context.json")
    sitting = minute_owner(posts, publish_at)
    if sitting is not None and slot_preparing_for_run(conn, publish_at, context.get("run_id", "")):
        return same_post(caption, sitting.get("text") or "")
    done = slot_already_done(conn, publish_at)
    if not done or done[0] not in {"scheduled", "queued"}:
        return False
    message_id = done[1]
    for post in posts:
        if str(post.get("id")) != message_id or not post.get("scheduled"):
            continue
        return schedule_matches(message_timestamp(post), publish_at) and same_post(
            caption, post.get("text") or ""
        )
    return False


def cover_blocker(run_dir: Path, caption: str) -> str:
    """Повторяем изменчивые условия отправки непосредственно перед расходом Kie."""
    plan = read_json(run_dir / "slot-plan.json")
    at = parse_iso(plan["publish_at"])
    if (run_dir / "publish-result.json").exists():
        return "already_processed"
    conn = connect(memory_dir(repo_root()) / "news.db")
    mode = resolve_mode(plan, at, plan["reason"], latest_ads(run_dir), now_msk())
    if mode.startswith("abort"):
        return mode
    if not publication_allowed():
        return ""
    if is_duplicate(conn, read_json(run_dir / "story.json"), own=True)[0]:
        return "duplicate"
    backend = os.environ.get("PUBLISH_BACKEND", "user").strip() or "user"
    chat = channel_env("NEWS_CHANNEL_ID")
    if not chat or backend not in {"user", "bot"} or (profile_id() != "football" and not channel_env("ADS_CHANNEL")):
        return "channel_unavailable"
    if backend == "bot":
        if mode == "schedule" or plan.get("batch_defer") or not channel_env("TELEGRAM_BOT_TOKEN"):
            return "channel_unavailable"
        return ""
    from newsagent.telegram_user import channel_posts

    try:
        posts = channel_posts(chat)
    except Exception:
        return "channel_unavailable"
    taken = slot_already_done(conn, at) or minute_owner(posts, at) is not None
    if taken and not cover_resume_same_post(conn, run_dir, caption, at, posts):
        return "slot_busy"
    clash = channel_clash(posts, caption, at, live=mode != "schedule")
    if clash:
        return "abort_too_close" if clash == "too_close" else "duplicate"
    mode = resolve_mode(plan, at, plan["reason"], latest_ads(run_dir), now_msk())
    return mode if mode.startswith("abort") else ""


def publish(run_dir: Path) -> int:
    if not run_matches_profile(run_dir):
        print("REFUSE выпуск принадлежит другому каналу")
        return 1
    result_path = run_dir / "publish-result.json"
    if result_path.exists():
        previous = read_json(result_path)
        if previous.get("status") in {"sent", "scheduled"} and previous.get("message_id"):
            print(f"already_published message_id={previous['message_id']}")
            return 0
        if previous.get("status") == "delivery_unknown":
            return recover_delivery(run_dir, previous)
    machine = read_json(run_dir / "machine.json") if (run_dir / "machine.json").exists() else {}
    if machine.get("status") != "PASS" or not critic_approved(run_dir):
        print("REFUSE publish before critic and machine PASS")
        return 1
    plan = read_json(run_dir / "slot-plan.json")
    caption = read_json(run_dir / "caption.json")
    current = machine_check(run_dir)
    if current["status"] != "PASS" or current.get("caption") != caption:
        print("REFUSE post changed after review")
        return 1
    photo_path = run_dir / read_json(run_dir / "design.json")["file"]
    story = read_json(run_dir / "story.json")
    context = read_json(run_dir / "context.json")
    publish_at = parse_iso(plan["publish_at"])
    allow = publication_allowed()
    if allow and context.get("publish_allow") is False:
        print("REFUSE пробный выпуск нельзя отправить в канал")
        return 1
    conn = connect(memory_dir(repo_root()) / "news.db")
    existing = slot_already_done(conn, publish_at)
    result = {"publish_at": iso(publish_at), "reason": plan["reason"]}
    if existing:
        status, message_id = existing
        result.update(status=status, message_id=message_id, detail="slot_already_occupied")
        write_json(result_path, result)
        print(f"already_occupied status={status}")
        return 0 if status in {"sent", "scheduled"} else 1

    def stop(status: str, detail: str = "") -> int:
        result.update(status=status, detail=detail)
        write_json(result_path, result)
        set_slot_status(conn, publish_at, "failed", context["run_id"])
        print(f"{status} {detail}".strip())
        return 1

    mode = resolve_mode(plan, publish_at, plan["reason"], latest_ads(run_dir), now_msk())
    if mode.startswith("abort"):
        return stop(mode)
    result.update(mode=mode, status="dry_run")
    if not allow:
        set_slot_status(conn, publish_at, "skipped", context["run_id"])
        write_json(result_path, result)
        print("dry_run")
        return 0
    if profile_id() != "football" and not channel_env("ADS_CHANNEL"):
        return stop("error", "нет канала рекламы для этого профиля")
    duplicate, dup_reason = is_duplicate(conn, story, own=True)
    if duplicate:
        return stop("duplicate", f"memory:{dup_reason}")
    backend = os.environ.get("PUBLISH_BACKEND", "user").strip() or "user"
    chat = channel_env("NEWS_CHANNEL_ID")
    if not chat or backend not in {"user", "bot"}:
        return stop("error", "check NEWS_CHANNEL_ID and PUBLISH_BACKEND")
    if backend != "user" and (mode == "schedule" or plan.get("batch_defer")):
        return stop("error", "batch schedule requires PUBLISH_BACKEND=user")
    if backend == "user":
        from newsagent.telegram_user import channel_posts

        try:
            posts = channel_posts(chat)
        except Exception as exc:
            return stop("channel_unavailable", safe_error(exc))
        sitting = minute_owner(posts, publish_at)
        if sitting is not None:
            return mark_scheduled(result, result_path, conn, publish_at, context["run_id"],
                                  story, sitting["id"], backend, "minute_already_taken",
                                  same_post(caption["plain"], sitting.get("text") or ""))
        clash = channel_clash(posts, caption["plain"], publish_at, live=mode != "schedule")
        if clash:
            return stop("abort_too_close" if clash == "too_close" else "duplicate", clash)
    elif not channel_env("TELEGRAM_BOT_TOKEN"):
        return stop("error", "missing TELEGRAM_BOT_TOKEN")

    # Чтение канала могло занять время. Перепроверяем минуту и последнюю версию рекламы.
    now = now_msk()
    mode = resolve_mode(plan, publish_at, plan["reason"], latest_ads(run_dir), now)
    if mode == "wait_then_send":
        time.sleep((publish_at - now).total_seconds())
        if backend == "user":
            try:
                posts = channel_posts(chat)
            except Exception as exc:
                return stop("channel_unavailable", safe_error(exc))
        mode = resolve_mode(plan, publish_at, plan["reason"], latest_ads(run_dir), now_msk())
    if mode not in {"send", "schedule"}:
        return stop(mode if mode.startswith("abort") else "abort_too_early")
    if read_json(run_dir / "slot-plan.json") != plan or not critic_approved(run_dir):
        return stop("refused", "post changed during channel check")
    if mode == "send" and backend == "user":
        if minute_owner(posts, publish_at):
            return stop("abort_too_close", "minute_already_taken")
        clash = channel_clash(posts, caption["plain"], publish_at, live=True)
        if clash:
            return stop("abort_too_close" if clash == "too_close" else "duplicate", clash)
    if not reserve_story(conn, story):
        return stop("duplicate", "story URL is already reserved or published")

    # Запись до внешнего вызова. Потеря ответа или остановка процесса не открывает слот заново.
    result.update(status="delivery_unknown", mode=mode, backend=backend, channel_hash=hashlib.sha256(chat.encode()).hexdigest())
    write_json(result_path, result)
    set_slot_status(conn, publish_at, "delivery_unknown", context["run_id"])
    try:
        if backend == "user":
            sent = send_user(chat, photo_path, caption["plain"], caption["entities"],
                             publish_at if mode == "schedule" else None)
            message_id = str(getattr(sent, "id", None) or "")
        else:
            sent = send_bot(chat, photo_path, html_caption=caption["html"], plain_caption=caption["plain"],
                            entities=caption["entities"] if has_custom_emoji(caption) else [])
            message_id = str(sent.get("message_id") or "")
    except Exception as exc:
        if isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500:
            release_story_reservation(conn, story)
            return stop("error", safe_error(exc))
        result["detail"] = safe_error(exc)
        write_json(result_path, result)
        return recover_delivery(run_dir, result)

    if not message_id or (mode == "schedule" and not schedule_matches(message_timestamp(sent), publish_at)):
        result.update(detail="missing id or unexpected delivery minute", message_id=message_id)
        write_json(result_path, result)
        return recover_delivery(run_dir, result)

    if mode == "schedule":
        try:
            action, ids, kept_text = collapse_scheduled_copy(chat, int(message_id), caption["plain"], publish_at)
        except Exception as exc:
            result.update(detail=f"twin check: {safe_error(exc)}", message_id=message_id)
            write_json(result_path, result)
            return recover_delivery(run_dir, result)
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
                backend,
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
            "backend": backend,
            "detail": "",
        }
    )
    write_json(result_path, result)
    set_slot_status(conn, publish_at, status, context["run_id"], message_id)
    remember_story(conn, story, status)
    print(f"{status} message_id={message_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
