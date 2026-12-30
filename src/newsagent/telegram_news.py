from __future__ import annotations

import re
from datetime import datetime

from newsagent.caption import mostly_cyrillic
from newsagent.copytext import is_channel_plug, strip_emoji
from newsagent.feeds import build_item
from newsagent.vision import CONTEXT_CUE, STRUCTURAL_CUES

AD_MARK = re.compile(
    r"\berid\b|#реклама|#ad\b|реклама\.|на правах рекламы|промокод|партн[её]рск|розыгрыш|разыгрываем|"
    r"бонус|фрибет|(?<![а-яё])ставк|букмекер|коэффициент|прогноз на|квиз|приходите|запись на|скидк|подписывайтесь",
    re.IGNORECASE,
)
TAIL_LINE = re.compile(
    r"^(?:наш канал|наши каналы|соцсет|подпис|📲|➡️|👉|@\w+$|https?://|t\.me/|смотрите|читайте|источник|фото:|видео:)",
    re.IGNORECASE,
)
SIGNATURE = re.compile(r"(?:\s*[|•]\s*)?@\w{4,}\s*$")
MIN_TEXT = 40


def clean_post(text: str) -> str:
    """Текст поста без хвостов «наш канал», ссылок и подписи канала."""
    lines = []
    for raw in (text or "").replace("\xa0", " ").splitlines():
        line = raw.strip()
        if not line:
            continue
        # strip_emoji удаляет медали, но оставляет комбинируемый знак клавиши без VS16.
        if line[0] in "🥇🥈🥉":
            line = f"{'🥇🥈🥉'.index(line[0]) + 1}) " + line[1:]
        plain = strip_emoji(line)
        if not plain or TAIL_LINE.match(plain) or TAIL_LINE.match(line) or is_channel_plug(plain):
            continue
        plain = SIGNATURE.sub("", plain).strip()
        plain = re.sub(r"https?://\S+", "", plain).strip()
        if plain:
            lines.append(plain)
    return "\n".join(lines).strip()


def headline_of(text: str) -> tuple[str, str]:
    """Первая фраза поста — заголовок, остальное — summary."""
    cleaned = clean_post(text)
    if not cleaned:
        return "", ""
    first, _, rest = cleaned.partition("\n")
    if len(first) > 160:
        sentence = re.split(r"(?<=[.!?…])\s+", first, maxsplit=1)
        first = sentence[0]
        rest = (sentence[1] if len(sentence) > 1 else "") + ("\n" + rest if rest else "")
    return first.strip().rstrip(":").strip(), rest.strip()


def post_to_item(
    post: dict,
    source: dict,
    now: datetime,
    max_age_hours: float,
    lexicon: dict,
    stale_at: datetime | None = None,
) -> dict | None:
    posted = post.get("message_at")
    if not isinstance(posted, datetime) or posted.tzinfo is None or posted > now:
        return None
    raw = post.get("text") or ""
    if post.get("forwarded") or AD_MARK.search(raw):
        return None
    if post.get("has_video") and not post.get("photos"):
        return None
    if not post.get("photos") and source.get("require_photo", True):
        return None
    title, rest = headline_of(raw)
    body = clean_post(raw)
    # У таблиц и сеток подпись часто состоит из одной строки. Допускаем их до Vision.
    graphic = bool(post.get("photos") and (STRUCTURAL_CUES.search(body) or CONTEXT_CUE.search(body)))
    if len(body) < (12 if graphic else MIN_TEXT) or not mostly_cyrillic(body):
        return None
    return build_item(
        source,
        title=title,
        summary=rest or body,
        link=post.get("url") or "",
        published=post.get("message_at"),
        images=list(post.get("photos") or []),
        now=now,
        max_age_hours=max_age_hours,
        lexicon=lexicon,
        stale_at=stale_at,
        extra={
            "source_kind": "telegram",
            "views": int(post.get("views") or 0),
            "post_text": body[:2000],
            "short_post": len(body) <= 220,
        },
    )


def channel_items(
    posts: list[dict],
    source: dict,
    now: datetime,
    max_age_hours: float,
    lexicon: dict,
    stale_at: datetime | None = None,
) -> list[dict]:
    items: list[dict] = []
    for post in posts:
        item = post_to_item(post, source, now, max_age_hours, lexicon, stale_at=stale_at)
        if item:
            items.append(item)
    return items
