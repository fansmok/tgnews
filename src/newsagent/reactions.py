"""Комментарий держит только реакции Telegram и заменяет их на RestrictedEmoji."""
from __future__ import annotations

import json
import re

from newsagent.runtime import repo_root

ALLOWED_REACTIONS = (
    "❤",
    "👍",
    "👎",
    "🔥",
    "🥰",
    "👏",
    "😁",
    "🤔",
    "🤯",
    "😱",
    "🤬",
    "😢",
    "🎉",
    "🤩",
    "🤮",
    "💩",
    "🙏",
    "👌",
    "🕊",
    "🤡",
    "🥱",
    "🥴",
    "😍",
    "🐳",
    "❤‍🔥",
    "🌚",
    "🌭",
    "💯",
    "🤣",
    "⚡",
    "🍌",
    "🏆",
    "💔",
    "🤨",
    "😐",
    "🍓",
    "🍾",
    "💋",
    "🖕",
    "😈",
    "😴",
    "😭",
    "🤓",
    "👻",
    "👨‍💻",
    "👀",
    "🎃",
    "🙈",
    "😇",
    "😨",
    "🤝",
    "✍",
    "🤗",
    "🫡",
    "🎅",
    "🎄",
    "☃",
    "💅",
    "🤪",
    "🗿",
    "🆒",
    "💘",
    "🙉",
    "🦄",
    "😘",
    "💊",
    "🙊",
    "😎",
    "👾",
    "🤷‍♂",
    "🤷",
    "🤷‍♀",
    "😡",
    "😂",
)

_TABLE: dict[str, dict] | None = None


def _plain(value: str) -> str:
    return (value or "").replace("\ufe0f", "")


def _emoji_char(char: str) -> bool:
    code = ord(char)
    return (
        0x1F300 <= code <= 0x1FAFF
        or 0x2600 <= code <= 0x27BF
        or 0x1F1E6 <= code <= 0x1F1FF
        or 0x1F3FB <= code <= 0x1F3FF
        or code in {0xFE0F, 0x200D, 0x20E3, 0x2764}
    )


def reaction_table() -> dict[str, dict]:
    global _TABLE
    if _TABLE is not None:
        return _TABLE
    catalog = json.loads((repo_root() / "shared" / "emoji-catalog.json").read_text(encoding="utf-8"))
    allowed = {_plain(symbol) for symbol in ALLOWED_REACTIONS}
    table: dict[str, dict] = {}
    for item in catalog.get("items") or []:
        if item.get("set_name") != "RestrictedEmoji":
            continue
        key = _plain(item.get("fallback") or "")
        if key in allowed and key not in table and str(item.get("custom_emoji_id") or "").isdigit():
            table[key] = item
    _TABLE = table
    return table


def _needles() -> list[tuple[str, dict]]:
    pairs: list[tuple[str, dict]] = []
    seen: set[str] = set()
    for key, item in reaction_table().items():
        for form in (item.get("fallback") or "", key):
            if form and form not in seen:
                seen.add(form)
                pairs.append((form, item))
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def split_comment(text: str) -> tuple[list[dict], bool]:
    """Куски комментария. Второй флаг — в тексте был эмодзи вне списка реакций."""
    needles = _needles()
    parts: list[dict] = []
    buffer: list[str] = []
    foreign = False

    def flush() -> None:
        if buffer:
            parts.append({"text": "".join(buffer)})
            buffer.clear()

    index = 0
    while index < len(text):
        hit = None
        for form, item in needles:
            if text.startswith(form, index):
                hit = (form, item)
                break
        if hit:
            flush()
            form, item = hit
            parts.append(
                {
                    "text": item.get("fallback") or form,
                    "custom_emoji_id": str(item["custom_emoji_id"]),
                    "set_name": "RestrictedEmoji",
                }
            )
            index += len(form)
            if index < len(text) and text[index] == "\ufe0f":
                index += 1
            continue
        char = text[index]
        if _emoji_char(char):
            foreign = True
            index += 1
            continue
        buffer.append(char)
        index += 1
    flush()
    return parts, foreign


_SENSITIVE = re.compile(
    r"\b(?:погиб\w*|гибел\w*|сконча\w*|умер(?:ла|ло|ли)?|смерт\w*|траур\w*|трагеди\w*|трагическ\w*|"
    r"соболезн\w*|похорон\w*|памяти|минут\w* молчания|не стало|уш[её]л из жизни|ушл[аи] из жизни|уш[её]л от нас|простил\w* с телом|"
    r"травм\w*|повреждени\w*|перелом\w*|разрыв\w* (?:связ\w*|крест\w*|мышц\w*)|сотрясени\w*|"
    r"диагноз\w*|операци\w*|реанимаци\w*|госпитал\w*|больниц\w*|болезн(?:ь|и|ью|ей|ям|ями|ях)|онколог\w*|рак(?:а|ом)?|"
    r"инфаркт\w*|инсульт\w*|остановк\w* сердца|суицид\w*|самоубий\w*|депресси\w*|"
    r"нападени[ея] на (?:людей|болельщ\w*|игрок\w*)|избиени\w*|избил\w*|домогательств\w*|"
    r"насили\w*|изнасил\w*|убий\w*|убит\w*|жертв\w*|пострада\w*|ранени\w*|дтп|авари\w*|катастроф\w*|"
    r"теракт\w*|обстрел\w*|взрыв\w*|пожар\w*|землетрясени\w*|войн[аыейу]|несовершеннолет\w*|дет(?:и|ям|ей|ьми)|реб[её]н\w*|"
    r"died|death|killed|injur\w*|passed away|mourning|condolences|hospitali\w*|abuse|cancer|suicide)\b", re.I,
)


def sensitive_story(story: dict, copy: dict) -> bool:
    """Молчание важнее процента. Проверяем также исходник и подписи до сокращений редактора."""
    image = story.get("image_facts") or {}
    quote = copy.get("quote")
    content = [story.get(k) for k in ("title", "summary", "post_text")]
    content.extend([image.get("summary_ru"), image.get("facts"), copy.get("title"), copy.get("paragraphs"),
                    quote.get("text") if isinstance(quote, dict) else quote, copy.get("source_text")])
    return story.get("action") in {"injury", "memorial"} or any(_SENSITIVE.search(str(v)) for v in content if v)


def fan_issue(comment: str, reason: str) -> str:
    """У опроса две разные кнопки-реакции. Обычная реплика умещается в одну строку."""
    lines = comment.strip().splitlines()
    if len(lines) == 1 and reason != "poll":
        if (len(comment) > 110 or not re.search(r"\w", comment)
                or re.search(r"^(?:ну и |а )?(?:как вам|что думаете|согласны|ваше мнение)\W*$", comment, re.I)):
            return "invalid_one_liner"
        return ""
    if len(lines) not in (2, 3) or (len(lines) == 3 and not lines[0].strip().endswith("?")):
        return "invalid_poll"
    options = [line.partition("—") for line in lines[-2:]]
    signs = {_plain(head.strip()) for head, _, _ in options}
    choices = {re.sub(r"\W", "", tail.casefold()) for _, _, tail in options}
    if (len(signs) != 2 or not signs.issubset(reaction_table()) or len(choices) != 2 or "" in choices
            or any(any("custom_emoji_id" in part for part in split_comment(tail)[0]) for _, _, tail in options)):
        return "invalid_poll"
    return ""


def generic_cheer(comment: str) -> bool:
    """Убираем пустую похвалу. Многострочный опрос проверяется отдельно."""
    if not comment or "\n" in comment.strip() or re.search(r"\d", comment):
        return False
    text = " ".join(re.findall(r"[а-яёa-z]+", comment.casefold()))
    return bool(re.fullmatch(
        r"(?:так\w+|эт\w+) .{1,65} (?:запомнят|запомнится|запомним|не забудут|войд[её]т в историю)"
        r"|(?:вот это|просто|какой|какая) (?:старт|игра|класс|уровень|матч|красота|результат)", text,
    ))


def clean_comment(text: str) -> str:
    parts, _foreign = split_comment(text or "")
    cleaned = "".join(part["text"] for part in parts)
    cleaned = "\n".join(line.strip() for line in cleaned.splitlines())
    return " ".join(cleaned.split()) if "\n" not in cleaned else cleaned.strip()


def has_foreign_emoji(text: str) -> bool:
    _parts, foreign = split_comment(text or "")
    return foreign


LAUGH = ("🤣", "😁", "🤡", "😂")
_AGREE_WORDS = ("да", "прав", "верно", "согласен", "точно", "конечно", "красав", "заслужил")


def mismatched_reaction(comment: str | None) -> str:
    """Смех под строкой согласия («🤣 — да, он прав») читается как издёвка."""
    for line in (comment or "").splitlines():
        head, sep, tail = line.partition("—")
        if not sep:
            continue
        symbol = head.strip()
        words = tail.strip().lower().replace("ё", "е")
        if any(mark in symbol for mark in LAUGH) and words.startswith(_AGREE_WORDS):
            return line.strip()
    return ""
