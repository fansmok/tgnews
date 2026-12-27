from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import httpx
from bs4 import BeautifulSoup

from newsagent.ads import latest_versions
from newsagent.telegram_ids import chat_address
from newsagent.runtime import channel_env, memory_dir, MSK, file_lock, iso, parse_iso, read_json, repo_root, write_json

# Веб-превью канала может отставать на минуты: свежий текст из вебхука берётся, даже если его ещё не видно.
INBOX_FRESH = timedelta(minutes=15)

def username_of(channel: str) -> str | None:
    value = channel.strip()
    if value.startswith("https://t.me/"):
        value = value.removeprefix("https://t.me/").split("/")[0]
    if value.startswith("@"):
        value = value[1:]
    if value.startswith("-") or value.lstrip("-").isdigit():
        return None
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", value):
        return value
    return None


_BG_URL = re.compile(r"background-image:\s*url\(['\"]?([^'\")]+)['\"]?\)")
_VIEWS = re.compile(r"^([\d.,]+)\s*([KMkm]?)$")


def parse_views(raw: str) -> int:
    match = _VIEWS.match((raw or "").strip())
    if not match or not re.fullmatch(r"\d+(?:[.,]\d+)?", match.group(1)):
        return 0
    number = float(match.group(1).replace(",", "."))
    scale = {"k": 1_000, "m": 1_000_000}.get(match.group(2).lower(), 1)
    return int(number * scale)


def _post_text(node) -> str:
    for text_node in node.select(".tgme_widget_message_text"):
        classes = text_node.get("class") or []
        if "js-message_reply_text" in classes:
            continue
        if text_node.find_parent(class_="tgme_widget_message_reply"):
            continue
        for br in text_node.find_all("br"):
            br.replace_with("\n")
        # В веб-ленте место иногда записано только в alt значка.
        for image in text_node.select("img[alt]"):
            rank = image["alt"].strip()
            if re.fullmatch(r"[🥇🥈🥉]|\d\ufe0f?\u20e3", rank):
                image.replace_with(rank)
        return text_node.get_text("", strip=False).strip()
    return ""


def _photos(node) -> list[str]:
    found: list[str] = []
    for photo in node.select(".tgme_widget_message_photo_wrap"):
        if photo.find_parent(class_="tgme_widget_message_reply"):
            continue
        match = _BG_URL.search(photo.get("style") or "")
        if match:
            url = match.group(1)
            if url.startswith("//"):
                url = "https:" + url
            if url not in found:
                found.append(url)
    return found


def parse_public_html(html: str) -> list[dict]:
    """Посты из t.me/s/<канал>: новые первыми. Текст ответа (reply) в пост не попадает."""
    soup = BeautifulSoup(html, "lxml")
    messages: list[dict] = []
    for node in soup.select(".tgme_widget_message_wrap"):
        message = node.select_one(".tgme_widget_message") or node
        time_node = node.select_one(".tgme_widget_message_date time") or node.select_one("time")
        if not time_node or not time_node.get("datetime"):
            continue
        try:
            posted = datetime.fromisoformat(time_node["datetime"])
        except (TypeError, ValueError):
            continue
        if posted.tzinfo is None:
            continue
        text = _post_text(node)
        photos = _photos(node)
        if not text and not photos:
            continue
        post = message.get("data-post") or ""
        message_id = None
        if "/" in post and post.rsplit("/", 1)[1].isdigit():
            message_id = int(post.rsplit("/", 1)[1])
        views_node = node.select_one(".tgme_widget_message_views")
        messages.append(
            {
                "text": text,
                "message_at": posted,
                "message_id": message_id,
                "url": f"https://t.me/{post}" if post else "",
                "photos": photos,
                "views": parse_views(views_node.get_text(strip=True)) if views_node else 0,
                "has_video": bool(node.select(".tgme_widget_message_video_player, .tgme_widget_message_roundvideo_player")),
                "forwarded": bool(node.select_one(".tgme_widget_message_forwarded_from")),
                "edited": "edited" in (node.select_one(".tgme_widget_message_meta") or node).get_text(" ", strip=True).lower(),
            }
        )
    messages.reverse()
    return messages


def inspect_public(username: str) -> tuple[list[dict], bool]:
    response = httpx.get(
        f"https://t.me/s/{username}",
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=30,
        follow_redirects=True,
    )
    response.raise_for_status()
    messages = [item for item in parse_public_html(response.text) if item["text"]]
    hidden = not messages and "/s/" not in str(response.url)
    return messages, hidden


def fetch_public_posts(handle: str, timeout: float = 20, pages: int = 1) -> list[dict]:
    """Посты канала с фото и просмотрами. Вторая страница превью — чуть более старые посты."""

    def page(before: int | None) -> list[dict]:
        url = "https://t.me/s/" + handle
        if before:
            url += "?before=" + str(before)
        response = httpx.get(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ru-RU,ru;q=0.9"},
            timeout=timeout,
            follow_redirects=True,
        )
        response.raise_for_status()
        return parse_public_html(response.text)

    posts: list[dict] = []
    seen: set[str] = set()
    before: int | None = None
    for _ in range(max(1, pages)):
        try:
            rows = page(before)
        except httpx.HTTPError:
            if not posts:
                raise
            break
        oldest: int | None = None
        added = 0
        for post in rows:
            key = post.get("url") or str(post.get("message_id") or "")
            if not key or key in seen:
                continue
            seen.add(key)
            posts.append(post)
            added += 1
            message_id = post.get("message_id")
            if isinstance(message_id, int):
                oldest = message_id if oldest is None else min(oldest, message_id)
        if added == 0 or oldest is None or oldest == before:
            break
        before = oldest
    return posts



def fetch_public(username: str) -> list[dict]:
    messages, _hidden = inspect_public(username)
    return messages


def same_channel(chat: dict, channel: str) -> bool:
    username = username_of(channel)
    if username and str(chat.get("username") or "").lower() == username.lower():
        return True
    raw = chat_address(channel.strip())
    return raw.startswith("-") and str(chat.get("id")) == raw


def messages_from_updates(payload: dict, channel: str) -> tuple[list[dict], int | None]:
    rows = []
    offset = None
    for update in payload.get("result") or []:
        if "update_id" in update:
            offset = max(offset or 0, int(update["update_id"]) + 1)
        post = update.get("channel_post") or update.get("edited_channel_post") or {}
        chat = post.get("chat") or {}
        text = post.get("text") or post.get("caption") or ""
        if not text or not same_channel(chat, channel) or "date" not in post:
            continue
        stamp = post.get("edit_date") or post["date"]
        moment = datetime.fromtimestamp(int(stamp), tz=timezone.utc)
        rows.append({"text": text, "message_at": moment, "message_id": post.get("message_id")})
    return rows, offset


def inbox_path():
    return memory_dir(repo_root()) / "ads-inbox.json"


def read_inbox() -> list[dict]:
    path = inbox_path()
    if not path.exists():
        return []
    return read_json(path).get("messages") or []


def save_inbox(messages: list[dict]) -> None:
    stored = []
    for message in messages:
        moment = message["message_at"]
        stored.append(
            {
                "text": message["text"],
                "message_at": iso(moment) if not isinstance(moment, str) else moment,
                "message_id": message.get("message_id"),
            }
        )
    stored.sort(key=lambda row: row["message_at"])
    write_json(inbox_path(), {"messages": stored[-80:]})


def remember_updates(fresh: list[dict]) -> None:
    """Пуш из вебхука или getUpdates: правка поста заменяет старый текст с тем же message_id."""
    if not fresh:
        return
    with file_lock(inbox_path().with_suffix(".lock")):
        save_inbox(latest_versions(normalize_messages([*read_inbox(), *fresh])))


def pull_bot_updates(channel: str) -> list[dict]:
    token = channel_env("TELEGRAM_BOT_TOKEN")
    if not token:
        return []
    response = httpx.get(
        f"https://api.telegram.org/bot{token}/getUpdates",
        params={"limit": 100, "timeout": 0, "allowed_updates": '["channel_post","edited_channel_post"]'},
        timeout=20,
    )
    if response.status_code == 409:
        # Включён вебхук: апдейты приходят в webhook_ads.py и уже лежат в inbox.
        return normalize_messages(read_inbox())
    response.raise_for_status()
    fresh, offset = messages_from_updates(response.json(), channel)
    remember_updates(fresh)
    merged = read_inbox()
    if offset:
        httpx.get(
            f"https://api.telegram.org/bot{token}/getUpdates",
            params={"offset": offset, "timeout": 0},
            timeout=20,
        )
    return normalize_messages(merged)


def fetch_telethon(channel: str) -> list[dict]:
    from newsagent.telegram_user import connect_user, resolve_chat

    client = connect_user()
    try:
        rows = []
        for message in client.iter_messages(resolve_chat(client, channel), limit=40):
            if not getattr(message, "message", None):
                continue
            rows.append(
                {
                    "text": message.message,
                    "message_at": getattr(message, "edit_date", None) or message.date,
                    "message_id": message.id,
                }
            )
        return rows
    finally:
        client.disconnect()


def _plain(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def _merge_inbox(messages: list[dict], now: datetime | None = None) -> list[dict]:
    """Посты, которые пришли пушем (вебхук), добавляются к прочитанным: так правка видна сразу.

    Если канал прочитан, а старого текста из вебхука в нём нет — пост исправили или удалили, текст не берётся.
    """
    inbox = read_inbox()
    if not inbox:
        return messages
    now = now or datetime.now(timezone.utc)
    messages = normalize_messages(messages)
    by_id = {str(item["message_id"]): item for item in messages if item.get("message_id")}
    texts = {(item["message_at"].astimezone(MSK).date(), _plain(item["text"])) for item in messages}
    merged = list(messages)
    for item in inbox:
        moment = parse_iso(item["message_at"]) if isinstance(item["message_at"], str) else item["message_at"]
        known = by_id.get(str(item["message_id"])) if item.get("message_id") else None
        if known is not None:
            known_at = known["message_at"] if not isinstance(known["message_at"], str) else parse_iso(known["message_at"])
            if moment > known_at:
                known.update({"text": item["text"], "message_at": moment})
            continue
        if not item.get("message_id") and (moment.astimezone(MSK).date(), _plain(item["text"])) in texts:
            continue
        if messages and now - moment > INBOX_FRESH:
            continue
        merged.append({"text": item["text"], "message_at": moment, "message_id": item.get("message_id")})
    merged.sort(key=lambda row: row["message_at"] if not isinstance(row["message_at"], str) else parse_iso(row["message_at"]), reverse=True)
    return merged


def load_messages(channel: str) -> tuple[list[dict], str]:
    session = channel_env("TELEGRAM_STRING_SESSION")
    channel = chat_address(channel)
    username = username_of(channel)
    public: list[dict] = []
    hidden = False
    public_error = ""
    if username:
        try:
            public, hidden = inspect_public(username)
        except Exception as exc:  # noqa: BLE001
            # t.me/s отвечает 429/5xx с облачных IP: дальше Telethon или бот, а не отказ.
            public_error = f"{type(exc).__name__}: {exc}"
    if public:
        return _merge_inbox(public), "web"
    if session and channel_env("TELEGRAM_API_ID") and channel_env("TELEGRAM_API_HASH"):
        rows = fetch_telethon(channel)
        if rows or not username:
            return _merge_inbox(rows), "telethon"
    if channel_env("TELEGRAM_BOT_TOKEN"):
        bot_messages = pull_bot_updates(channel)
        if bot_messages:
            return sorted(bot_messages, key=lambda row: row["message_at"], reverse=True), "bot"
        if hidden:
            raise RuntimeError(
                "Канал рекламы скрывает историю. Бот в канале есть, но старые посты Telegram не отдаёт. "
                "Опубликуйте расписание ещё раз после добавления бота."
            )
    if public_error:
        raise RuntimeError(f"канал рекламы не прочитан: {public_error}")
    if username and not hidden:
        raise RuntimeError("канал рекламы не прочитан: пустое превью Telegram")
    raise RuntimeError("ADS_CHANNEL is private and TELEGRAM_STRING_SESSION is not configured")


def delete_scheduled(chat: str, message_id: str) -> bool:
    token = channel_env("TELEGRAM_BOT_TOKEN")
    if not token or not chat or not message_id:
        return False
    response = httpx.post(
        f"https://api.telegram.org/bot{token}/deleteMessage",
        data={"chat_id": chat, "message_id": message_id},
        timeout=20,
    )
    if response.status_code != 200:
        return False
    return bool(response.json().get("ok"))


def normalize_messages(messages: list[dict]) -> list[dict]:
    normalized = []
    for message in messages:
        moment = message["message_at"]
        if isinstance(moment, str):
            moment = parse_iso(moment)
        normalized.append({**message, "message_at": moment})
    return normalized
