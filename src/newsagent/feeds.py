from __future__ import annotations

import calendar
import math
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

import feedparser

from newsagent.lexicon import classify, event_key, load_lexicon
from newsagent.memory import canonical_url, jaccard, shared_amount, shared_person_count, similar, title_norm, topic_overlap
from newsagent.runtime import iso
from newsagent.tg_sources import stale_reason


FEATURE = re.compile(r"\b(journey|inside story|who are)\b|гид по", re.IGNORECASE)
SKIP_URL = re.compile(
    r"/sounds/|/podcast|/audio/|youtube\.com|youtu\.be|video\.sports\.ru|sports\.ru/video/",
    re.IGNORECASE,
)
VIDEO_DIGEST = re.compile(r"\b(?:видео[\s-]?дайджест|video[\s-]+digest)\b", re.IGNORECASE)
ACTION_BONUS = {"result": 6, "transfer": 6, "injury": 5, "sack": 5, "red-card": 3, "contract": 3}
FRESH_ACTIONS = {"result", "lineup"}
FRESH_SECONDS = 30 * 60
NOISE_PENALTY = 12
STAR_BONUS = 4
COVERAGE_BONUS = 5
COVERAGE_CAP = 15
HOT_CAP = 10
MSK = ZoneInfo("Europe/Moscow")


def _struct_to_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        stamp = calendar.timegm(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(stamp, tz=timezone.utc)


def _entry_dt(entry: dict) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        parsed = _struct_to_dt(entry.get(key))
        if parsed:
            return parsed
    for key in ("published", "updated"):
        raw = entry.get(key)
        if not raw:
            continue
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    return None


def image_urls(entry: dict) -> list[str]:
    found: list[str] = []

    def add(url: str | None) -> None:
        if url and url.startswith("http") and url not in found:
            found.append(url)

    for item in entry.get("media_content") or []:
        add(item.get("url") or item.get("href"))
    for item in entry.get("media_thumbnail") or []:
        add(item.get("url") or item.get("href"))
    for item in entry.get("enclosures") or []:
        mime = (item.get("type") or "").lower()
        href = item.get("href") or item.get("url")
        if mime.startswith("image") or (href and any(href.lower().split("?")[0].endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp"))):
            add(href)
    return found


def recency_points(age: float | None) -> int:
    """Свежая новость последних часов весит больше: 10 очков в первый час, ноль после ~7 часов."""
    if age is None:
        return 0
    return max(0, min(10, int(round(10 - max(0.0, age) * 1.5))))


def build_item(
    source: dict,
    *,
    title: str,
    summary: str,
    link: str,
    published: datetime | None,
    images: list[str],
    now: datetime,
    max_age_hours: float,
    lexicon: dict,
    extra: dict | None = None,
    stale_at: datetime | None = None,
) -> dict | None:
    """Одна карточка-кандидат для RSS и Telegram. None — новость не подходит.

    stale_at — минута слота. Итог матча и состав проверяются к ней, а не к моменту отбора:
    свежий в 9:00 счёт нельзя ставить на вечер.
    """
    if not title or not link or SKIP_URL.search(link) or VIDEO_DIGEST.search(title) or VIDEO_DIGEST.search(summary):
        return None
    age = None
    if published is not None:
        age = (now.astimezone(timezone.utc) - published.astimezone(timezone.utc)).total_seconds() / 3600
        if age < -1:
            return None
    verdict = classify(title, summary, lexicon, link)
    if not verdict["keep"]:
        return None
    moment_age = age
    moment_now = now
    if published is not None and stale_at is not None:
        moment_age = (stale_at.astimezone(timezone.utc) - published.astimezone(timezone.utc)).total_seconds() / 3600
        moment_now = stale_at
    if stale_reason(f"{title}\n{summary}", moment_age, published=published, now=moment_now):
        return None
    if verdict["action"] in FRESH_ACTIONS:
        if moment_age is None or moment_age * 3600 > FRESH_SECONDS:
            return None
    elif age is not None and age > max_age_hours:
        return None
    day = (published or now).astimezone(MSK).date().isoformat()
    feature_penalty = 8 if FEATURE.search(title) else 0
    fresh_bonus = 40 if verdict["action"] in FRESH_ACTIONS else 0
    noise_penalty = NOISE_PENALTY if verdict["noise"] else 0
    star_bonus = min(2, len(verdict["stars"])) * STAR_BONUS
    score = (
        source.get("weight", 1)
        + verdict["tier"] * 2
        + star_bonus
        + recency_points(age)
        + ACTION_BONUS.get(verdict["action"], 0)
        + fresh_bonus
        - feature_penalty
        - noise_penalty
    )
    item = {
        "source_id": source["id"],
        "source_kind": source.get("kind", "rss"),
        "source_weight": source.get("weight", 1),
        "lang": source.get("lang", ""),
        "title": title,
        "summary": summary[:2000],
        "url": canonical_url(link),
        "published_at": iso(published) if published else "",
        "age_hours": None if age is None else round(age, 2),
        "image_urls": images,
        "clubs": verdict["clubs"],
        "competitions": verdict["competitions"],
        "stars": verdict["stars"],
        "noise": verdict["noise"],
        "action": verdict["action"],
        "tier": verdict["tier"],
        "event_key": event_key(day, verdict["action"], verdict["clubs"]),
        "score": score,
    }
    if extra:
        item.update(extra)
    return item


def parse_feed(
    payload: bytes | str,
    source: dict,
    now: datetime,
    max_age_hours: float,
    lexicon: dict | None = None,
    stale_at: datetime | None = None,
) -> list[dict]:
    lexicon = lexicon or load_lexicon()
    parsed = feedparser.parse(payload)
    items: list[dict] = []
    for entry in parsed.entries:
        item = build_item(
            source,
            title=(entry.get("title") or "").strip(),
            summary=(entry.get("summary") or entry.get("description") or "").strip(),
            link=(entry.get("link") or "").strip(),
            published=_entry_dt(entry),
            images=image_urls(entry),
            now=now,
            max_age_hours=max_age_hours,
            lexicon=lexicon,
            stale_at=stale_at,
        )
        if item:
            items.append(item)
    return items


def apply_views(items: list[dict]) -> list[dict]:
    """Просмотры Telegram относительно своего канала: пост, который набирает быстрее медианы, обсуждают."""
    by_source: dict[str, list[float]] = {}
    for item in items:
        if item.get("views"):
            by_source.setdefault(item["source_id"], []).append(_velocity(item))
    for item in items:
        pool = by_source.get(item["source_id"]) or []
        if not item.get("views") or len(pool) < 3:
            continue
        base = median(pool) or 1.0
        ratio = _velocity(item) / base
        hot = max(-4, min(HOT_CAP, int(round(math.log2(max(ratio, 1e-3)) * 4))))
        item["hot"] = hot
        item["score"] += hot
    return items


def _velocity(item: dict) -> float:
    age = item.get("age_hours")
    hours = max(0.5, float(age)) if age is not None else 3.0
    return float(item.get("views") or 0) / hours


def same_story(left: dict, right: dict) -> bool:
    if left["url"] == right["url"]:
        return True
    left_norm, right_norm = title_norm(left["title"]), title_norm(right["title"])
    if similar(left_norm, right_norm) >= 0.62:
        return True
    if left.get("event_key") and left["event_key"] == right.get("event_key"):
        if left.get("action") == "result" or jaccard(left_norm, right_norm) >= 0.3:
            return True
    left_text = f"{left.get('title') or ''} {(left.get('summary') or '')[:300]}"
    right_text = f"{right.get('title') or ''} {(right.get('summary') or '')[:300]}"
    people = shared_person_count(left_text, right_text)
    if people >= 2:
        return True
    shared_clubs = set(left.get("clubs") or []) & set(right.get("clubs") or [])
    shared_stars = set(left.get("stars") or []) & set(right.get("stars") or [])
    if people >= 1 and topic_overlap(left_text, right_text):
        return True
    # Тот же человек того же клуба — один сюжет при любой формулировке.
    if people >= 1 and (shared_clubs or shared_stars):
        return True
    if (shared_clubs or shared_stars) and shared_amount(left_text, right_text):
        return True
    return False


def dedupe_batch(items: list[dict]) -> list[dict]:
    """Склеивает одну историю из разных источников. Чем больше источников, тем выше новость."""
    clusters: list[dict] = []
    for item in sorted(items, key=lambda row: row["score"], reverse=True):
        home = next((cluster for cluster in clusters if same_story(cluster["lead"], item)), None)
        if home is None:
            clusters.append({"lead": dict(item), "members": [item]})
            continue
        home["members"].append(item)
    kept: list[dict] = []
    for cluster in clusters:
        lead = cluster["lead"]
        sources = {member["source_id"] for member in cluster["members"]}
        coverage = len(sources)
        lead["coverage"] = coverage
        if coverage > 1:
            lead["score"] += min(COVERAGE_CAP, COVERAGE_BONUS * (coverage - 1))
            lead["also"] = [
                {"source_id": member["source_id"], "url": member["url"], "title": member["title"]}
                for member in cluster["members"][1:6]
            ]
            images = list(lead.get("image_urls") or [])
            for member in cluster["members"][1:]:
                if lead["url"].startswith("tgpost:") or member["url"].startswith("tgpost:"):
                    continue  # Приватное медиа связано только с исходным постом.
                for url in member.get("image_urls") or []:
                    if url not in images:
                        images.append(url)
            lead["image_urls"] = images
        kept.append(lead)
    kept.sort(key=lambda row: row["score"], reverse=True)
    return kept
