from __future__ import annotations

import re

NAV_MARKERS = (
    "главная",
    "меню",
    "навигац",
    "матч-центр",
    "трансфер",
    "видео",
    "таблиц",
    "календар",
    "подписаться",
    "войти",
    "поиск",
    "хоккей",
    "баскетбол",
    "теннис",
    "читайте также",
    "все новости",
)

MENU_FACT_RULE = (
    "Если текст страницы похож на меню сайта — короткие пункты разделов, чужие заголовки, "
    "«читайте также», — не добавляй факты вне заголовка и summary карточки. "
    "Минуту, счёт, цитату и имена бери только из title и summary."
)

BOLD_SPAN_RULE = (
    "bold_spans — точные подстроки абзацев. "
    "Если абзаца нет, bold_spans оставь пустым. "
    "Если абзац есть, сначала счёт, сумма, минута или срок, и только если эта цифра есть в title или summary. "
    "Если такой цифры в абзаце нет, положи в bold_spans ключевое имя человека из абзаца "
    "(игрок или тренер): уже написанную подстроку, без кавычек клуба. Имя не выдумывай. "
    "Если нет и имени, выдели короткую оговорку из абзаца, которой нет в заголовке."
)

_EMOJI = re.compile(
    "["
    "\U0001F1E0-\U0001F1FF"
    "\U0001F300-\U0001FAFF"
    "\u2600-\u27BF"
    "\uFE0F"
    "\u200D"
    "]+"
)


def looks_like_menu(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 8:
        return False
    short = sum(1 for line in lines if len(line) <= 40)
    if short / len(lines) < 0.6:
        return False
    lowered = text.lower().replace("ё", "е")
    hits = sum(1 for marker in NAV_MARKERS if marker in lowered)
    return hits >= 3


def source_for_copy(title: str, summary: str, page: str) -> tuple[str, bool]:
    menu = looks_like_menu(page)
    parts = [part.strip() for part in (title, summary, "" if menu else page) if part and part.strip()]
    return "\n".join(parts), menu


def strip_emoji(text: str) -> str:
    cleaned = _EMOJI.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _unwrap_quote(text: str) -> str:
    cleaned = text.strip()
    if len(cleaned) >= 2 and cleaned[0] in "«\"“" and cleaned[-1] in "»\"”":
        return cleaned[1:-1].strip()
    return cleaned


def _flat(text: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", " ", text.lower().replace("ё", "е")).strip()


_META = {
    "высказал",
    "высказался",
    "поделился",
    "рассказал",
    "заявил",
    "сказал",
    "отметил",
    "прокомментировал",
    "вспомнил",
    "воспоминание",
    "воспоминаниями",
    "период",
    "периоде",
    "выступление",
    "выступлений",
    "игра",
    "игре",
    "игрой",
    "комментарий",
    "интервью",
}


def _tokens(text: str) -> set[str]:
    stop = {"и", "в", "во", "на", "с", "к", "о", "об", "от", "для", "по", "из", "за", "что", "это", "как", "уже", "его", "ее", "не"}
    return {token for token in _flat(text).split() if token not in stop and len(token) > 2}


def _clubs(text: str) -> set[str]:
    return {_flat(item) for item in re.findall(r"«([^»]+)»", text)}


def _names(text: str) -> set[str]:
    return {word.lower().replace("ё", "е") for word in re.findall(r"[А-ЯЁ][а-яё]+", text)}


# С заглавной, но это не человек: падежи и общие слова футбольного текста.
_NOT_A_PERSON = {
    "англия",
    "англии",
    "англией",
    "бундеслига",
    "будет",
    "очень",
    "германия",
    "германии",
    "гол",
    "гола",
    "голов",
    "группа",
    "европа",
    "европы",
    "если",
    "испания",
    "испании",
    "источник",
    "италия",
    "италии",
    "клуб",
    "клуба",
    "клубе",
    "когда",
    "команда",
    "команды",
    "кубок",
    "кубка",
    "лига",
    "лиге",
    "лиги",
    "матч",
    "матча",
    "матче",
    "может",
    "москва",
    "никто",
    "официально",
    "перед",
    "пенальти",
    "полуфинал",
    "после",
    "примера",
    "просто",
    "россия",
    "россии",
    "рпл",
    "сборная",
    "сборной",
    "сезон",
    "сезона",
    "серия",
    "снова",
    "сможет",
    "сегодня",
    "судья",
    "судьи",
    "только",
    "трансфер",
    "трансфера",
    "финал",
    "финала",
    "франция",
    "франции",
    "чемпион",
    "чемпионов",
    "чемпионат",
    "чемпионата",
    "чтобы",
}


def invented_persons(text: str, source: str) -> list[str]:
    """Имена с заглавной внутри фразы, которых нет в источнике.

    Первое слово строки не считается: это часто «Сможет», а не фамилия.
    Склонение сходится по первым четырём буквам (Сафонов / Сафонову).
    """
    source_flat = _flat(source)
    source_words = [token for token in source_flat.split() if len(token) >= 4]
    found: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"[А-ЯЁA-Z][а-яёa-z]{3,}", text or ""):
        if match.start() == 0 or text[match.start() - 1] in ".!?\n":
            continue
        word = match.group(0)
        key = word.lower().replace("ё", "е")
        if key in seen or key in _NOT_A_PERSON:
            continue
        seen.add(key)
        stem = key[:4]
        if any(token.startswith(stem) for token in source_words):
            continue
        found.append(word)
    return found


def keep_summary_fact(title: str, paragraphs: list[str], summary: str) -> list[str]:
    """Факт из summary, которого нет в заголовке, остаётся абзацем."""
    if any(part.strip() for part in paragraphs):
        return paragraphs
    fact = summary.strip()
    if not fact or engagement_line(fact) or restates_title(title, fact):
        return [part for part in paragraphs if part.strip()]
    if len(fact) > 320:
        fact = fact[:320].rsplit(" ", 1)[0].strip()
    return [fact]


def person_span(body: str) -> str:
    clubs = {item.lower().replace("ё", "е") for item in re.findall(r"«([^»]+)»", body)}
    for match in re.finditer(r"[А-ЯЁ][а-яё]{3,}", body):
        if match.start() == 0:
            continue
        if body[match.start() - 1] in ".!?\n":
            continue
        word = match.group(0)
        if word.lower().replace("ё", "е") in clubs:
            continue
        return word
    return ""


def clause_outside_title(title: str, body: str) -> str:
    parts = re.split(r"[,;]", body)
    if len(parts) < 2:
        return ""
    tail = parts[-1].strip().rstrip(".").strip()
    if not (4 <= len(tail) <= 80):
        return ""
    folded = tail.lower().replace("ё", "е")
    if folded in title.lower().replace("ё", "е"):
        return ""
    if tail not in body:
        return ""
    return tail


def restates_title(title: str, paragraph: str) -> bool:
    """Абзац не нужен, если он только говорит то же, что заголовок."""
    title_flat = _flat(title)
    para_flat = _flat(paragraph)
    if not title_flat or not para_flat:
        return False
    if para_flat == title_flat or para_flat in title_flat or title_flat in para_flat:
        return True
    if set(re.findall(r"\d+", paragraph)) - set(re.findall(r"\d+", title)):
        return False
    if _clubs(paragraph) - _clubs(title):
        return False
    if _names(paragraph) - _names(title):
        return False
    title_tokens = _tokens(title)
    para_tokens = _tokens(paragraph)
    if not para_tokens or not title_tokens:
        return False
    fresh = para_tokens - title_tokens
    return not fresh or fresh <= _META


def _without_quote(text: str, quote: str) -> str:
    cleaned = text
    for piece in (f"«{quote}»", f"\"{quote}\"", f"“{quote}”", quote):
        cleaned = cleaned.replace(piece, " ")
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip(" \t:—-–")


def detach_quote(title: str, paragraphs: list[str], quote_text: str) -> tuple[str, list[str], str]:
    """Цитата живёт только в блоке цитаты. Заголовок и абзац её не повторяют."""
    quote = _unwrap_quote(quote_text)
    original_title = title.strip()
    if quote:
        title = _without_quote(original_title, quote)
        if len(title) < 8:
            title = _without_quote(original_title.split(":")[0], quote) or original_title
    kept: list[str] = []
    for part in paragraphs:
        cleaned = _without_quote(part, quote) if quote else part.strip()
        flat = _flat(cleaned)
        if not flat or engagement_line(cleaned) or restates_title(title, cleaned):
            continue
        kept.append(cleaned)
    body_flat = _flat(title + " " + " ".join(kept))
    if quote and _flat(quote) in body_flat:
        quote = ""
    return title.strip(), kept, quote


_SPEAKER = re.compile(
    r"(?:слова|словах|словам|заявлени[еяю]|реплик[уаие]|комментари[йяю])\s+([А-ЯЁ][а-яё]{3,})"
)
_SAID = re.compile(r"сказал|заявил|отметил|подчеркнул|написал|по словам|как сказал|как заявил")


def _stem(name: str) -> str:
    low = name.casefold().replace("ё", "е")
    for ending in ("ого", "ему", "ой", "ей", "ом", "ем", "а", "я", "у", "ю", "ы", "и"):
        if len(low) > len(ending) + 3 and low.endswith(ending):
            return low[: -len(ending)]
    return low


def _speaker_is_quoted(text: str, stem: str) -> bool:
    folded = text.casefold().replace("ё", "е")
    for match in re.finditer(r"«[^»]{8,}»", text):
        spoken = match.group(0)
        if " " not in spoken:
            continue
        window = folded[max(0, match.start() - 80) : match.end() + 80]
        if stem in window:
            return True
    return False


def _speaker_states_it(text: str, stem: str) -> bool:
    for sentence in re.split(r"[.!?]\n|[.!?]\s+", text):
        folded = sentence.casefold().replace("ё", "е")
        if stem not in folded or not _SAID.search(folded):
            continue
        if re.search(r"на слова|на заявление|на реплику|на комментарий", folded):
            continue
        return True
    return False


def reaction_missing_words(title: str, paragraphs: list[str], quote: dict | None) -> str:
    """Реакция на чужие слова без самих слов. Пустая строка — пост понятен."""
    body = " ".join([title, *[part for part in paragraphs if part]])
    names = []
    for match in _SPEAKER.finditer(body):
        name = match.group(1)
        if name not in names:
            names.append(name)
    if not names:
        return ""
    author = _stem((quote or {}).get("author") or "")
    for name in names:
        stem = _stem(name)
        if not stem:
            continue
        if author.startswith(stem) or stem in ((quote or {}).get("author") or "").casefold().replace("ё", "е"):
            continue
        if _speaker_is_quoted(body, stem) or _speaker_states_it(body, stem):
            continue
        return name
    return ""


_STATEMENT = re.compile(
    r"(?:выступил\w*|опубликовал\w*|сделал\w*|распространил\w*|выпустил\w*|направил\w*)\s+(?:с\s+)?"
    r"(?:официальн\w+\s+|открыт\w+\s+)?(?:заявлени|обращени|письм|позици)|"
    r"заявлени\w*\s+(?:по поводу|по теме|в связи|касательно|относительно)|"
    r"(?:высказал\w*|отреагировал\w*|прокомментировал\w*|ответил\w*)\s+(?:на|о|об|по поводу)\s",
    re.IGNORECASE,
)
_CONTENT = re.compile(
    r"«[^»]{12,}»|(?<![а-яё])что(?![а-яё])|по словам|по мнению|потому что|из-за того|:\s*[«\"]|"
    r"потребовал\w*|попросил\w*|призвал\w*|обвинил\w*|назвал\w*|считает|уверен\w*|"
    r"предложил\w*|пообещал\w*|намерен\w*|раскритиковал\w*|извинил\w*|"
    r"\bsaid\b|\bsays\b|\bclaimed\b|\bdemanded\b|\baccused\b",
    re.IGNORECASE,
)
# «Объяснил, почему» обещает причину. Сама частица «почему» её не содержит.
_TEASER_WHY = re.compile(
    r"(?:объясн\w*|рассказ\w*|поясн\w*|раскры\w*|поведа\w*|разъясн\w*)\s*,?\s*почему",
    re.IGNORECASE,
)
_ENGAGEMENT = re.compile(
    r"^(?:"
    r"как вам|"
    r"нравится(?:\s+вам)?|"
    r"что думаете|"
    r"ваше мнение|"
    r"за или против|"
    r"согласны|"
    r"норм|"
    r"огонь|"
    r"ставьте|"
    r"голосуйте|"
    r"проголосуйте|"
    r"кто лучше|"
    r"кто хуже"
    r")[\s?!.🔥]*$",
    re.IGNORECASE,
)


def engagement_line(text: str) -> bool:
    """Опрос или призыв к реакции из чужого канала — не переносим в абзац."""
    cleaned = text.strip()
    if not cleaned:
        return False
    if len(cleaned) > 48:
        return False
    folded = _flat(cleaned)
    if _ENGAGEMENT.match(folded):
        return True
    # короткий вопрос без фактов
    if cleaned.endswith("?") and len(folded.split()) <= 5 and not re.search(r"\d", cleaned):
        return not (_names(cleaned) or _clubs(cleaned))
    return False


LIST_TEASER = re.compile(
    r"(?:"
    r"сам(?:ые|ый|ая|ое)|"
    r"топ(?:[\s-]?\d+|\s|$)|"
    r"список|"
    r"рейтинг|"
    r"номинант|"
    r"дорог(?:ие|ой|ая)|"
    r"лучш(?:ие|ий|ая)|"
    r"худш(?:ие|ий|ая)|"
    r"шедевр дня"
    r")",
    re.IGNORECASE,
)


def _explained_why_without_reason(body: str) -> bool:
    """«Газзаев объяснил, почему Динамо…» без причины и без следующей фразы с фактом."""
    match = _TEASER_WHY.search(body)
    if not match:
        return False
    if _CONTENT.search(body):
        return False
    tail_from = body[match.start() :]
    if re.search(r"почему[^.]{0,80}:\s*\S.{12,}", tail_from, re.IGNORECASE):
        return False
    end = len(body)
    for mark in ".!?\n":
        found = body.find(mark, match.start())
        if found != -1:
            end = min(end, found)
    tail = body[end + 1 :]
    for chunk in re.split(r"[\n]+", tail):
        chunk = chunk.strip()
        if not chunk or chunk.endswith("?"):
            continue
        if len(chunk.split()) >= 4:
            return False
    return True


def statement_missing_content(title: str, paragraphs: list[str], quote: dict | None) -> bool:
    """Заявление или «объяснил, почему» без сути: читатель не понимает, о чём речь."""
    body = "\n".join([title, *[part for part in paragraphs if part]])
    if ((quote or {}).get("text") or "").strip():
        return False
    if _explained_why_without_reason(body):
        return True
    if not _STATEMENT.search(body):
        return False
    return not _CONTENT.search(body)


def list_teaser_without_names(title: str, paragraphs: list[str], source_text: str = "") -> bool:
    """Рейтинг/топ/список, где суть — картинка или опрос, а в тексте нет ни одной персоны."""
    from newsagent.memory import person_skeletons

    lead = title.strip()
    if not LIST_TEASER.search(lead):
        lowered = lead.lower()
        if not (("трансфер" in lowered or "сборн" in lowered) and ("истори" in lowered or "сам" in lowered)):
            return False
    body = "\n".join(part for part in [title, *paragraphs, source_text] if part and str(part).strip())
    names = {s for s in person_skeletons(body) if len(s) >= 4}
    return not names


def repeats_quote(title: str, paragraphs: list[str], quote_text: str) -> bool:
    quote = _flat(quote_text)
    if len(quote) < 12:
        return False
    return quote in _flat(title + " " + " ".join(paragraphs))
