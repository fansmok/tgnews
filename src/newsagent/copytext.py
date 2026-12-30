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

RANK_MARK = re.compile(r"^(\d{1,2})(?:\ufe0f?\u20e3\s*|[.)]\s+)(?=\S)")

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
    parts = []
    for raw in (title, summary, "" if menu else page):
        part = (raw or "").strip()
        if not part or part in parts:
            continue
        if len(parts) == 1 and part.startswith(parts[0] + "\n"):
            parts.clear()
        parts.append(part)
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
    "через",
    "спустя",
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
        prefix = text[:match.start()].rstrip(" \t")
        if not prefix or prefix[-1] in ".!?\n" or re.fullmatch(r"[^\w]*", prefix.split("\n")[-1]):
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


# Строка-самопиар: канал, мессенджер, соцсеть, призыв подписаться. Не новость.
_PLUG_ANY = re.compile(
    r"(?:наш(?:и|его|ему|ем|ём)?\s+канал\w*|наши\s+каналы|^(?:мы в )?соцсет\w*|\bнаш(?:и|их|им|ими|ей)? (?:в )?соцсет\w*|^подпис\w*|^@[a-z0-9_]{3,}$"
    r"|^(?:видео|фото|источник)\s*:|^текстом на сайте$|^ссылка\b)",
    re.IGNORECASE,
)
_PLUG_SHORT = re.compile(
    r"(?:в\s+приложени\w*|мы\s+в\s+(?:max|макс\w*|мах\w*|телег\w*|тг\b|вк\b|инст\w*|tiktok|youtube|ютуб\w*|дзен\w*)"
    r"|наш(?:е|и|его)?\s+(?:телеграм\w*|тг\b|инст\w*|тик-?ток\w*|youtube|ютуб\w*|вк\b|дзен\w*|max|макс\w*|мах\w*)"
    r"|(?:telegram|телеграм\w*).{0,30}(?:\bmax\b|макс|мах)|(?:\bmax\b|макс|мах).{0,30}(?:telegram|телеграм)"
    r"|в\s+[«\"']?(?:max|максе|макс\w*|мах\w*))",
    re.IGNORECASE,
)
_PLUG_LABEL = re.compile(
    r"^(?:youtube|tiktok|instagram|vk(?:\s+видео)?|дзен|max|макс|мах)"
    r"(?:\s*\|\s*(?:youtube|tiktok|instagram|vk(?:\s+видео)?|дзен|max|макс|мах|видео))*$",
    re.IGNORECASE,
)
_PLUG_HANDLE = re.compile(r"^[a-z][a-z0-9_]{5,}$")


def is_channel_plug(line: str) -> bool:
    """Чужая подпись: канал, MAX, Telegram, соцсеть, @handle, «подписывайтесь»."""
    plain = strip_emoji(line or "").strip(" \t|•—–-")
    if not plain:
        return False
    if _PLUG_ANY.search(plain) or _PLUG_LABEL.fullmatch(plain) or _PLUG_HANDLE.fullmatch(plain):
        return True
    return len(plain) <= 100 and _PLUG_SHORT.search(plain) is not None


def without_promo(text: str) -> str:
    """Подпись чужого канала не считается фактом новости."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip() and not is_channel_plug(line)]
    return "\n".join(lines).strip()


def keep_summary_fact(title: str, paragraphs: list[str], summary: str) -> list[str]:
    """Факт из summary, которого нет в заголовке, остаётся абзацем."""
    paragraphs = [part for part in (without_promo(part) for part in paragraphs) if part.strip()]
    if any(part.strip() for part in paragraphs):
        return paragraphs
    fact = without_promo(summary)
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
    r"«[^»]{12,}»|(?<![а-яё])что(?![а-яё])|по словам|по мнению|:\s*[«\"]|"
    r"потребовал\w*|попросил\w*|призвал\w*|обвинил\w*|назвал\w*|считает|уверен\w*|"
    r"предложил\w*|пообещал\w*|намерен\w*|раскритиковал\w*|извинил\w*|"
    r"\bsaid\b|\bsays\b|\bclaimed\b|\bdemanded\b|\baccused\b",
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


def statement_missing_content(title: str, paragraphs: list[str], quote: dict | None) -> bool:
    """«Выступили с заявлением» без того, что заявлено: читателю не понятен контекст."""
    body = " ".join([title, *[part for part in paragraphs if part]])
    if not _STATEMENT.search(body):
        return False
    if ((quote or {}).get("text") or "").strip():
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
    names = {item for item in person_skeletons(body) if len(item) >= 4}
    return not names


# Цитата от первого лица: человек говорит про себя, а не оценивает чужой сюжет.
_FIRST_PERSON = re.compile(
    r"(?<!\w)(?:я|мне|меня|мной|мою|моя|мой|моё|мое|мои)(?!\w)",
    re.IGNORECASE,
)
# Новость, которая без цифры пустая: список, таблица, рейтинг, рекорд, набор стоимостей.
FIGURE_CLAIM = re.compile(
    r"таблиц|рейтинг|топ(?:[\s-]?\d+|\b)|список|номинант|бомбардир|ассистент|символическ|"
    r"рыночн\w+\s+стоимост|стоимост\w+\s+игрок|(?<!\w)рекорд(?!\w)|статистик|"
    r"transfermarkt|трансфермаркт|инфографик|в цифрах",
    re.IGNORECASE,
)
# Картинка-доска, а не портрет одного рекорда. На ней несколько строк или сумм.
BOARD_CAPTION = re.compile(
    r"таблиц|рейтинг|топ(?:[\s-]?\d+|\b)|список|номинант|бомбардир|ассистент|символическ|"
    r"рыночн\w+\s+стоимост|стоимост\w+\s+игрок|статистик\w*\s+игрок|"
    r"transfermarkt|трансфермаркт|инфографик|в цифрах|сетк|жеребь",
    re.IGNORECASE,
)
_QUOTE_GLUE = {
    "очень",
    "уже",
    "этого",
    "этом",
    "этот",
    "эта",
    "эти",
    "была",
    "было",
    "были",
    "будет",
    "просто",
    "вообще",
    "только",
    "когда",
    "если",
    "после",
    "через",
    "который",
    "которая",
    "которые",
}


def _story_tokens(text: str) -> set[str]:
    return {token for token in _tokens(text) if len(token) >= 5 and token not in _QUOTE_GLUE}


def _digits(text: str) -> set[str]:
    return set(re.findall(r"\d+", text or ""))


_ORDINAL = re.compile(
    r"\d+\s*(?:тур\w*|сезон\w*|год\w*|лет\w*|раза|раз\b)|(?<!\d)(?:19|20)\d{2}(?!\d)",
    re.IGNORECASE,
)
_ADJECTIVE_END = re.compile(r"(?:ый|ий|ой|ая|ое|ее|ые|ие|ого|ему)$", re.IGNORECASE)


def _has_news_figure(text: str) -> bool:
    """Цифра новости. Номер тура, сезон и год сами по себе фактом не считаются."""
    return bool(_digits(_ORDINAL.sub(" ", text or "")))


def _quote_names_someone(text: str) -> bool:
    """В цитате есть человек. Одно короткое слово в начале («Вечер вышел…») — не фамилия."""
    from newsagent.memory import _GENERIC_NAMES, _NAME, _token_is_club, consonant_skeleton

    tokens = _NAME.findall(text or "")
    kept = 0
    for token in tokens:
        folded = token.lower().replace("ё", "е")
        if folded in _GENERIC_NAMES or _ADJECTIVE_END.search(folded) or _token_is_club(token):
            continue
        skeleton = consonant_skeleton(token)
        short = len(skeleton) in {2, 3} and token[:1].isupper()
        if not (len(skeleton) >= 4 or short):
            continue
        kept += 1
    if kept >= 2:
        return True
    if kept == 0:
        return False
    # Одна короткая заглавная в начале фразы без других имён — обычное начало предложения.
    first = tokens[0]
    skeleton = consonant_skeleton(first)
    return not (len(skeleton) <= 3 and len(tokens) == 1)


def quote_off_plot(title: str, paragraphs: list[str], quote: dict | None) -> bool:
    """Цитата про другой сюжет: ни героя, ни клуба, ни цифры, ни слов новости в ней нет.

    Короткая оценка без своего героя («мы были сильнее») остаётся. Реплика про себя
    или про другого человека, которого в новости нет, — отдельная новость.
    """
    text = ((quote or {}).get("text") or "").strip()
    author = ((quote or {}).get("author") or "").strip()
    if not text or not author:
        return False
    story = " ".join([title, *[part for part in paragraphs if part]])
    from newsagent.memory import _NAME, _post_clubs, shared_person_count

    if shared_person_count(author, story) >= 1 or shared_person_count(text, story) >= 1:
        return False
    if _post_clubs(text) & _post_clubs(story):
        return False
    if _digits(text) & _digits(story):
        return False
    if _story_tokens(text) & _story_tokens(story):
        return False
    if _FIRST_PERSON.search(text) or (_post_clubs(text) - _post_clubs(story)):
        return True
    if _quote_names_someone(text):
        return True
    # Своя цифра и имя: «Карла продадут за 40» под заметкой про другой сюжет.
    return bool(_digits(text) and _NAME.findall(text))


def value_update_without_amount(title: str, paragraphs: list[str], quote_text: str = "") -> bool:
    """Список, таблица, рейтинг, рекорд или набор сумм без единой цифры: новость не о чём."""
    body = "\n".join(part for part in [title, *paragraphs, quote_text] if part and str(part).strip())
    if not FIGURE_CLAIM.search(body):
        return False
    return not _has_news_figure(body)


def repeats_quote(title: str, paragraphs: list[str], quote_text: str) -> bool:
    quote = _flat(quote_text)
    if len(quote) < 12:
        return False
    return quote in _flat(title + " " + " ".join(paragraphs))
