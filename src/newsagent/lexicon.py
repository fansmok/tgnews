from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from newsagent.channel import file as channel_file, football, load as channel_config

ACTION_RULES: list[tuple[str, list[str]]] = [
    ("transfer", ["transfer", "signing", "signs", "sign ", "deal", "трансфер", "переход", "подписал", "подпишет", "аренда", "купил", "купит", "прода"]),
    ("injury", ["injur", "травм", "поврежд", "выбыл", "limps off"]),
    ("sack", ["sack", "fired", "dismiss", "увол", "отставк"]),
    ("red-card", ["red card", "sent off", "красную карточ", "удален", "удалён"]),
    ("contract", ["contract", "контракт", "продлил", "продлит"]),
    ("debut", ["debut", "дебют"]),
    ("lineup", ["line-up", "lineup", "starting xi", "состав на матч", "составы на"]),
    ("result", []),
]

SCORE_RE = re.compile(r"(?<![\d:.,/])(\d{1,2})[ \t]*([:\-–])[ \t]*(\d{1,2})(?![\d:/]|[.,]\d)")
TIP_RE = re.compile(r"прогноз|(?<![а-яё])ставк|коэффициент|букмекер|(?<![\w-])экспресс", re.IGNORECASE)
_MOTOR = re.compile(
    r"(?<!\w)(?:formula(?:[\s-]*(?:1|one))|f1|формула(?:[\s-]*1)?)(?!\w)|/auto(?:/|$)|formulaone|formula-1",
    re.IGNORECASE,
)
_DIGEST = re.compile(
    r"football[\s-]+daily|email[\s-]+digest|видео[\s-]?дайджест|video[\s-]+digest|(?<!\w)дайджест\w*",
    re.IGNORECASE,
)


def load_lexicon(path: Path | None = None) -> dict:
    if path is None and not football():
        return {key: [] for key in ("clubs", "competitions", "stars", "domestic_ru", "other_sports", "football_words")}
    file_path = path or channel_file("lexicon")
    return json.loads(file_path.read_text(encoding="utf-8"))


@lru_cache(maxsize=4096)
def _pattern(alias: str) -> re.Pattern[str]:
    stem = alias.lower().replace("ё", "е")
    if stem.endswith("*"):
        return re.compile(rf"(?<!\w){re.escape(stem[:-1])}", re.IGNORECASE)
    return re.compile(rf"(?<!\w){re.escape(stem)}(?!\w)", re.IGNORECASE)


def find_ids(text: str, entries: list[dict]) -> list[str]:
    lowered = text.lower().replace("ё", "е")
    found: list[str] = []
    ordered = sorted(entries, key=lambda item: max(len(alias) for alias in item["aliases"]), reverse=True)
    for entry in ordered:
        if entry["id"] in found:
            continue
        for alias in sorted(entry["aliases"], key=len, reverse=True):
            if _pattern(alias.replace("ё", "е")).search(lowered):
                found.append(entry["id"])
                break
    return found


_ACTION_PATTERNS: dict[str, re.Pattern[str]] = {}

# «переход» без границы слова ловил «переходные матчи», «sign» — «design», «deal» — «ideal».
_TRANSFER_EXTRA = re.compile(
    r"(?<!\w)(?:переход(?:а|е|ом|у|ы)?|перейд\w*|переш[её]л\w*)(?!\w)|(?<!\w)sign(?:s|ed|ing)?(?!\w)|(?<!\w)deal(?:s)?(?!\w)"
)


def _action_pattern(action: str, needles: list[str]) -> re.Pattern[str]:
    if action not in _ACTION_PATTERNS:
        skip = {"переход", "sign ", "signs", "signing", "deal"} if action == "transfer" else set()
        parts = [rf"(?<!\w){re.escape(needle.strip())}" for needle in needles if needle not in skip]
        _ACTION_PATTERNS[action] = re.compile("|".join(parts)) if parts else re.compile(r"(?!x)x")
    return _ACTION_PATTERNS[action]


def merge_story_clubs(clubs: list[str], *texts: str, lexicon: dict | None = None) -> list[str]:
    """Дополняет clubs из русского/английского текста поста и карточки (до двух клубов)."""
    entries = (lexicon or load_lexicon())["clubs"]
    merged: list[str] = []
    for club in clubs:
        if club and club not in merged:
            merged.append(club)
    if len(merged) >= 2:
        return merged[:2]
    for text in texts:
        if not (text or "").strip():
            continue
        found = find_ids(text, entries)
        if len(found) > 2:
            continue
        for club in found:
            if club not in merged:
                merged.append(club)
            if len(merged) >= 2:
                return merged[:2]
    return merged


POINTS_RE = re.compile(r"(?<![\d:.,/])(\d{1,3})[ \t]*([:\-–])[ \t]*(\d{1,3})(?![\d:/]|[.,]\d)")


def match_scores(text: str) -> list[str]:
    """Отличать табло от времени, схемы расстановки, диапазона и даты."""
    scores = []
    mode = channel_config().get("score", "standard")
    if mode == "none":
        return []
    for match in (POINTS_RE if mode == "points" else SCORE_RE).finditer(text):
        left, sep, right = match.groups()
        if mode == "standard" and max(int(left), int(right)) > 15:
            continue
        if mode == "points" and sep == ":" and int(left) <= 23 and len(right) == 2 and int(right) <= 59:
            continue
        if len(right) > 1 and right.startswith("0"):
            continue
        before, after = text[:match.start()], text[match.end():]
        if sep == ":" and len(right) == 2 and re.search(r"\b(?:в|с|до|после)\s*$", before, re.I):
            continue
        if sep != ":" and (re.search(r"\d\s*[-–]\s*$", before) or
                           re.match(r"\s*(?:[-–]\s*\d|млн|лет|дн|недел|месяц|сезон|минут|%)", after, re.I)):
            continue
        scores.append(f"{left} : {right}")
    return scores


def detect_action(text: str) -> str:
    lowered = text.lower().replace("ё", "е")
    if match_scores(lowered):
        return "result"
    for action, needles in ACTION_RULES:
        if action == "result":
            continue
        if _action_pattern(action, needles).search(lowered):
            return action
        if action == "transfer" and _TRANSFER_EXTRA.search(lowered):
            return action
    return "news"


def is_roundup(*parts: str) -> bool:
    """Подборка нескольких новостей под одной обложкой. Фото относится к обложке, не к каждой строке."""
    text = "\n".join(part for part in parts if part)
    return bool(_DIGEST.search(text))


def scope_matches(text: str, key: str) -> list[str]:
    normalized = " ".join(text.casefold().replace("ё", "е").split())
    return [term for term in channel_config().get(key, []) if _pattern(term.strip()).search(normalized)]


def scope_issue(text: str) -> str:
    if scope_matches(text, "exclude"):
        return "channel_excluded"
    if channel_config().get("include") and not scope_matches(text, "include"):
        return "outside_channel"
    return ""


def classify(title: str, summary: str, lexicon: dict | None = None, url: str = "") -> dict:
    lexicon = lexicon or load_lexicon()
    text = f"{title}\n{summary}".replace("ё", "е")
    lowered = text.lower()
    clubs = find_ids(text, lexicon["clubs"])
    competitions = find_ids(text, lexicon["competitions"])
    stars = find_ids(text, lexicon.get("stars") or [])
    domestic = find_ids(text, [{"id": item, "aliases": [item]} for item in lexicon["domestic_ru"]])
    domestic += [stem for stem in lexicon.get("domestic_stems", []) if re.search(rf"(?<!\w){re.escape(stem)}", lowered)]
    other_sport = any(_pattern(word).search(lowered) for word in lexicon["other_sports"])
    football_word = any(_pattern(word).search(lowered) for word in lexicon["football_words"])
    noise = [word for word in lexicon.get("noise") or [] if word in lowered]
    action = detect_action(text)
    club_entries = {item["id"]: item for item in lexicon["clubs"]}
    tiers = {club_entries[club].get("tier") for club in clubs}
    top = "top" in tiers
    russian = bool(tiers & {"ru-top", "ru"})
    foreign = bool([club for club in clubs if not str(club_entries[club].get("tier")).startswith("ru")] or competitions)
    located = f"{title}\n{summary}\n{url}"

    drop_reason = scope_issue(text)
    if is_roundup(located):
        drop_reason = "digest"
    elif football() and _MOTOR.search(located):
        drop_reason = "other_sport"
    elif TIP_RE.search(lowered):
        drop_reason = "betting"
    elif other_sport and (not foreign or channel_config().get("include")):
        drop_reason = "other_sport"
    elif not channel_config().get("include") and not foreign and not russian and not domestic and not stars and not football_word:
        drop_reason = "not_football"

    if top or any(item in competitions for item in ("ucl", "world-cup", "euros", "ballon-dor")):
        tier = 6
    elif foreign:
        tier = 3
    elif "ru-top" in tiers:
        tier = 4
    elif russian or domestic:
        tier = 2
    else:
        tier = 0
    if scope_matches(text, "prioritize"):
        tier += 3
    return {
        "keep": not drop_reason,
        "drop_reason": drop_reason,
        "clubs": clubs,
        "competitions": competitions,
        "stars": stars,
        "action": action,
        "tier": tier,
        "domestic": domestic,
        "noise": noise,
    }


def event_key(day: str, action: str, clubs: list[str]) -> str:
    if not clubs:
        return ""
    return f"{day}|{action}|{','.join(sorted(clubs))}"
