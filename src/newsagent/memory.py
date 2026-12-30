from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
STALE_LOCK = timedelta(minutes=90)
MEMORY_DAYS = 2


def canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "yclid", "gclid"}
    ]
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return urlunsplit((parts.scheme.lower() or "https", host, parts.path.rstrip("/"), urlencode(query), ""))


def title_norm(text: str) -> str:
    cleaned = text.lower().replace("ё", "е")
    cleaned = re.sub(r"[^0-9a-zа-я]+", " ", cleaned)
    return " ".join(cleaned.split())


def similar(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right).ratio()


def jaccard(left: str, right: str) -> float:
    a = set(left.split())
    b = set(right.split())
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


_LATIN_CONS = {
    "b": "б",
    "c": "к",
    "d": "д",
    "f": "ф",
    "g": "г",
    "h": "х",
    "j": "ж",
    "k": "к",
    "l": "л",
    "m": "м",
    "n": "н",
    "p": "п",
    "q": "к",
    "r": "р",
    "s": "с",
    "t": "т",
    "v": "в",
    "w": "в",
    "x": "кс",
    "z": "з",
}
_CYR_VOWELS = set("аеёиоуыэюяйьъ")
_NAME = re.compile(r"[A-Za-zА-ЯЁ][A-Za-zА-ЯЁа-яё]{3,}")
_GENERIC_NAMES = {
    "breaking",
    "exclusive",
    "live",
    "news",
    "official",
    "report",
    "reports",
    "rumour",
    "rumors",
    "rumours",
    "transfer",
    "transfers",
    "update",
    "video",
    "watch",
    "видео",
    "новости",
    "новость",
    "обзор",
    "официально",
    "срочно",
    "трансфер",
    "трансфера",
    "трансферы",
    "эксклюзив",
    "transfermarkt",
    "матч",
    "матча",
    "матче",
    "матчу",
    "матчи",
    "кубок",
    "кубка",
    "кубке",
    "кубку",
    "финал",
    "финала",
    "финале",
    "сезон",
    "сезона",
    "сезоне",
    "клуб",
    "клуба",
    "клубе",
    "клубу",
    "лига",
    "лиги",
    "лиге",
    "лигу",
    "гол",
    "гола",
    "голе",
    "голу",
    "евро",
    "счет",
    "счета",
    "счету",
    "игра",
    "игры",
    "игре",
    "игру",
    "тура",
    "туре",
    "туру",
    "состав",
    "состава",
    "голкипер",
    "голкипера",
    "вингера",
    "вингер",
    "вратарь",
    "тренер",
}
_CLUB_SKELETONS: set[str] | None = None


def consonant_skeleton(token: str) -> str:
    chars: list[str] = []
    for char in token.lower().replace("ё", "е"):
        if "a" <= char <= "z":
            mapped = _LATIN_CONS.get(char)
            if mapped:
                chars.append(mapped)
        elif ("а" <= char <= "я" or char == "ё") and char not in _CYR_VOWELS:
            chars.append(char)
    return "".join(chars)


def _club_skeletons() -> set[str]:
    global _CLUB_SKELETONS
    if _CLUB_SKELETONS is None:
        from newsagent.lexicon import load_lexicon

        found: set[str] = set()
        for club in load_lexicon().get("clubs") or []:
            for alias in club.get("aliases") or []:
                plain = alias.replace("*", "")
                for part in re.findall(r"[a-zа-яе]{4,}", plain.lower().replace("ё", "е")):
                    skeleton = consonant_skeleton(part)
                    if len(skeleton) >= 2:
                        found.add(skeleton)
        _CLUB_SKELETONS = found
    return _CLUB_SKELETONS


def _skeleton_close(left: str, right: str) -> bool:
    short, long = (left, right) if len(left) <= len(right) else (right, left)
    # Короткая фамилия (Кейн, Карл) совпадает только целиком: «Карл» не равен «Карлос».
    if len(short) < 4:
        return short == long and len(short) >= 2
    return long.startswith(short) and len(long) - len(short) <= 2


def _is_club_skeleton(skeleton: str, blocked: set[str]) -> bool:
    return any(_skeleton_close(skeleton, club) for club in blocked)


_CLUB_HEADS: set[str] | None = None


def _club_heads() -> set[str]:
    """Первые четыре буквы алиаса клуба. Короткий скелет «Карл» и «Крылья» совпадает, слово — нет."""
    global _CLUB_HEADS
    if _CLUB_HEADS is None:
        from newsagent.lexicon import load_lexicon

        heads: set[str] = set()
        for club in load_lexicon().get("clubs") or []:
            for alias in club.get("aliases") or []:
                plain = alias.replace("*", "").lower().replace("ё", "е")
                for part in re.findall(r"[a-zа-яе]{4,}", plain):
                    heads.add(part[:4])
        _CLUB_HEADS = heads
    return _CLUB_HEADS


def _token_is_club(token: str) -> bool:
    skeleton = consonant_skeleton(token)
    if len(skeleton) >= 4:
        return _is_club_skeleton(skeleton, _club_skeletons())
    folded = token.lower().replace("ё", "е")
    if len(folded) < 4:
        return _is_club_skeleton(skeleton, _club_skeletons())
    return folded[:4] in _club_heads()


_SLUG_GLUE = {
    "after",
    "against",
    "before",
    "between",
    "board",
    "contender",
    "contenders",
    "culture",
    "daily",
    "despite",
    "during",
    "email",
    "entitlement",
    "football",
    "from",
    "goal",
    "hot",
    "inside",
    "into",
    "line",
    "manager",
    "meeting",
    "minutes",
    "news",
    "next",
    "over",
    "players",
    "preview",
    "report",
    "review",
    "seat",
    "shortlist",
    "story",
    "their",
    "this",
    "thrashing",
    "under",
    "with",
    "about",
    "betrayal",
    "champions",
    "league",
    "match",
    "nacelen",
    "podpisat",
    "podpishet",
    "press",
    "symptom",
    "toxic",
    "travmirovannogo",
    "travmirovannomu",
    "vingera",
    "zamenu",
}


def slug_person_skeletons(url: str) -> set[str]:
    """Фамилия из пары имя-фамилия в последнем куске URL, даже если заголовок её не содержит."""
    slug = urlsplit(url or "").path.lower().replace("ё", "е").rstrip("/").split("/")[-1]
    raw = [token for token in re.split(r"[-_]+", slug) if re.fullmatch(r"[a-z]{4,}", token)]
    kept: dict[int, str] = {}
    for index, token in enumerate(raw):
        if token in _GENERIC_NAMES or token in _SLUG_GLUE:
            continue
        if _token_is_club(token):
            continue
        skeleton = consonant_skeleton(token)
        if len(skeleton) < 3:
            continue
        kept[index] = skeleton
    return {skeleton for index, skeleton in kept.items() if index - 1 in kept}


def _story_names(title: str, url: str) -> set[str]:
    return person_skeletons(title) | slug_person_skeletons(url)


def person_skeletons(title: str) -> set[str]:
    found: set[str] = set()
    for token in _NAME.findall(title or ""):
        if token.lower().replace("ё", "е") in _GENERIC_NAMES:
            continue
        skeleton = consonant_skeleton(token)
        # «Карл», «Салах», «Мусиала»: три согласных. Две — «Кейн», «Дис».
        short_surname = len(skeleton) in {2, 3} and token[:1].isupper()
        if not (len(skeleton) >= 4 or short_surname):
            continue
        if _token_is_club(token):
            continue
        found.add(skeleton)
    return found


def _same_person(left: set[str], right: set[str]) -> bool:
    for name in left:
        for previous in right:
            if _skeleton_close(name, previous):
                return True
    return False


def shared_person_count(left: str, right: str, *, left_url: str = "", right_url: str = "") -> int:
    """Сколько разных людей из левого текста есть и в правом (склонения, латиница и slug URL)."""
    other = person_skeletons(right) | slug_person_skeletons(right_url)
    names = person_skeletons(left) | slug_person_skeletons(left_url)
    return sum(1 for name in names if _same_person({name}, other))


# Один и тот же тип события, какими бы словами его ни пересказали.
# «продать», «оферта» и «следит» — сделка. «реабилитация» и «травма» — здоровье.
_ACTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("deal", re.compile(r"трансфер|прода|оферт|предложен|покуп|аренда|переход(?!н)|подпиш|интересу|следит|борьб", re.I)),
    ("body", re.compile(r"травм|поврежд|реабилитац|восстанов|выбыл", re.I)),
    ("contract", re.compile(r"контракт|продл", re.I)),
    ("job", re.compile(r"увол|отставк", re.I)),
    ("value", re.compile(r"стоимост|рыночн|оценк", re.I)),
    ("record", re.compile(r"(?<!\w)рекорд(?!\w)", re.I)),
    ("hotel", re.compile(r"отел", re.I)),
    ("bench", re.compile(r"скамейк|состав", re.I)),
    ("replay", re.compile(r"повтор", re.I)),
)


def topic_overlap(left: str, right: str) -> bool:
    """Общий тип события, а не общее слово. Одно только имя героя сюжетом не считается."""

    def acts(text: str) -> set[str]:
        return {name for name, pattern in _ACTS if pattern.search(text or "")}

    return bool(acts(left) & acts(right))


def shared_amount(left: str, right: str) -> bool:
    """Общая крупная цифра: 60 млн в двух пересказах. Год и мелкий счёт не считаются."""

    def amounts(text: str) -> set[str]:
        found = set()
        for item in re.findall(r"\d+", text or ""):
            if len(item) >= 2 and not item.startswith(("19", "20")) and int(item) >= 10:
                found.add(item)
        return found

    return bool(amounts(left) & amounts(right))


def _day_clubs(event_key: str) -> tuple[str, set[str]]:
    parts = (event_key or "").split("|")
    if len(parts) < 3 or not parts[0]:
        return "", set()
    return parts[0], {club for club in parts[2].split(",") if club}


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS stories (
            id INTEGER PRIMARY KEY,
            url TEXT UNIQUE,
            title TEXT,
            title_norm TEXT,
            event_key TEXT,
            action TEXT,
            source_id TEXT,
            published_at TEXT,
            created_at TEXT,
            status TEXT,
            summary TEXT
        );
        CREATE TABLE IF NOT EXISTS slots (
            publish_at TEXT PRIMARY KEY,
            run_id TEXT,
            status TEXT,
            message_id TEXT,
            updated_at TEXT
        );
        """
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(stories)")}
    if "summary" not in columns:
        conn.execute("ALTER TABLE stories ADD COLUMN summary TEXT")
    return conn


def _now() -> str:
    return datetime.now(MSK).isoformat(timespec="seconds")


def list_scheduled(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT publish_at, message_id, run_id FROM slots WHERE status = 'scheduled'"
    ).fetchall()
    return [
        {"publish_at": row["publish_at"], "message_id": row["message_id"] or "", "run_id": row["run_id"] or ""}
        for row in rows
    ]


def occupied_slots(conn: sqlite3.Connection) -> set[datetime]:
    rows = conn.execute(
        "SELECT publish_at, status, updated_at FROM slots WHERE status IN ('preparing', 'scheduled', 'queued', 'sent', 'delivery_unknown')"
    ).fetchall()
    taken: set[datetime] = set()
    now = datetime.now(MSK)
    for row in rows:
        updated = datetime.fromisoformat(row["updated_at"])
        if row["status"] == "preparing" and now - updated > STALE_LOCK:
            continue
        taken.add(datetime.fromisoformat(row["publish_at"]))
    return taken


def try_lock_slot(conn: sqlite3.Connection, publish_at: datetime, run_id: str) -> bool:
    key = _minute_key(publish_at)
    now = _now()
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT status, updated_at, run_id FROM slots WHERE publish_at = ?", (key,)).fetchone()
    if row and row["status"] in {"preparing", "scheduled", "queued", "sent", "delivery_unknown"}:
        updated = datetime.fromisoformat(row["updated_at"])
        stale = row["status"] == "preparing" and datetime.now(MSK) - updated > STALE_LOCK
        same_run = row["run_id"] == run_id and row["status"] == "preparing"
        if not stale and not same_run:
            conn.execute("COMMIT")
            return False
    conn.execute(
        """
        INSERT INTO slots (publish_at, run_id, status, message_id, updated_at)
        VALUES (?, ?, 'preparing', '', ?)
        ON CONFLICT(publish_at) DO UPDATE SET
            run_id = excluded.run_id,
            status = 'preparing',
            updated_at = excluded.updated_at
        """,
        (key, run_id, now),
    )
    conn.execute("COMMIT")
    return True


def set_slot_status(
    conn: sqlite3.Connection,
    publish_at: datetime,
    status: str,
    run_id: str,
    message_id: str = "",
) -> None:
    with conn:
        _put_slot(conn, _minute_key(publish_at), status, run_id, message_id)


def _put_slot(conn: sqlite3.Connection, key: str, status: str, run_id: str, message_id: str) -> None:
    conn.execute(
        """
        INSERT INTO slots (publish_at, run_id, status, message_id, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(publish_at) DO UPDATE SET
            run_id = excluded.run_id,
            status = excluded.status,
            message_id = excluded.message_id,
            updated_at = excluded.updated_at
        """,
        (key, run_id, status, message_id, _now()),
    )


def pending_slots(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    """Посты, которые уже стоят в отложке Telegram или в очереди бота и ещё не вышли."""
    rows = conn.execute(
        "SELECT publish_at, run_id, status, message_id FROM slots WHERE status IN ('scheduled', 'queued')"
    ).fetchall()
    pending = []
    for row in rows:
        moment = datetime.fromisoformat(row["publish_at"]).astimezone(MSK)
        if moment > now:
            pending.append({**dict(row), "publish_at": moment})
    return sorted(pending, key=lambda row: row["publish_at"])


def move_slot(conn: sqlite3.Connection, old: datetime, new: datetime) -> None:
    old_key = _minute_key(old)
    new_key = _minute_key(new)
    if old_key == new_key:
        return
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT run_id, status, message_id FROM slots WHERE publish_at = ?", (old_key,)).fetchone()
    if row:
        conn.execute("DELETE FROM slots WHERE publish_at = ?", (old_key,))
        conn.execute(
            """
            INSERT INTO slots (publish_at, run_id, status, message_id, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(publish_at) DO UPDATE SET
                run_id = excluded.run_id,
                status = excluded.status,
                message_id = excluded.message_id,
                updated_at = excluded.updated_at
            """,
            (new_key, row["run_id"], row["status"], row["message_id"], _now()),
        )
    conn.execute("COMMIT")


def _minute_key(moment: datetime) -> str:
    return moment.astimezone(MSK).replace(second=0, microsecond=0).isoformat(timespec="seconds")


def adopt_channel_slots(
    conn: sqlite3.Connection,
    scheduled: list[tuple[int, datetime]],
    sent: list[datetime],
    now: datetime,
) -> dict:
    """Сверяет слоты с каналом: отложка и лента Telegram — правда, а news.db на новой VM пустая.

    Отложка без строки в базе становится `scheduled` (её можно переносить из паузы), пост ленты — `sent`.
    Будущая строка `scheduled`, которой больше нет в отложке, — пост удалили руками, слот свободен.
    """
    # Сначала собираем снимок целиком. Два поста могут поменяться местами,
    # а вместо удалённого в ту же минуту может уже стоять новый.
    planned: dict[str, str] = {}
    for message_id, when in sorted(scheduled):
        planned.setdefault(_minute_key(when), str(message_id))
    added = moved = dropped = 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = {row["publish_at"]: row for row in conn.execute("SELECT * FROM slots")}
        by_message = {str(row["message_id"]): row for row in rows.values()
                      if row["status"] == "scheduled" and row["message_id"]}
        live_ids = set(planned.values())
        for message_id, old in by_message.items():
            key = old["publish_at"]
            if planned.get(key) == message_id:
                continue
            if message_id not in live_ids:
                if datetime.fromisoformat(key) <= now + timedelta(minutes=2):
                    continue
                dropped += 1
            if key not in planned:
                _put_slot(conn, key, "skipped", old["run_id"], message_id)
        for key, message_id in planned.items():
            row = rows.get(key)
            if row and row["status"] in {"sent", "delivery_unknown"}:
                continue
            old = by_message.get(message_id)
            if old:
                if old["publish_at"] == key:
                    continue
                run_id = old["run_id"]
                moved += 1
            else:
                run_id = "telegram"
                added += 1
            _put_slot(conn, key, "scheduled", run_id, message_id)
        for key in {_minute_key(when) for when in sent} - planned.keys():
            row = rows.get(key)
            if row and row["status"] in {"sent", "delivery_unknown"}:
                continue
            _put_slot(conn, key, "sent", "telegram", "")
            added += 1
    return {"added": added, "moved": moved, "dropped": dropped}


def prune_history(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    """Оставляет истории постов и слоты только за последние два дня."""
    moment = now or datetime.now(MSK)
    cutoff = (moment - timedelta(days=MEMORY_DAYS)).isoformat(timespec="seconds")
    stories = conn.execute("DELETE FROM stories WHERE created_at < ?", (cutoff,)).rowcount
    conn.execute("DELETE FROM slots WHERE publish_at < ?", (cutoff,))
    conn.commit()
    return stories


LIVE_STATUSES = ("picked", "reserved", "scheduled", "sent")


def is_duplicate(conn: sqlite3.Connection, item: dict, *, own: bool = False) -> tuple[bool, str]:
    """own=True: сюжет уже выбран этим выпуском (picked/reserved), сравниваем только с остальными."""
    prune_history(conn)
    url = canonical_url(item["url"])
    row = conn.execute("SELECT status FROM stories WHERE url = ?", (url,)).fetchone()
    if row and not (own and row["status"] in {"picked", "reserved"}):
        return True, "url"
    norm = title_norm(item.get("title") or "")
    since = (datetime.now(MSK) - timedelta(days=MEMORY_DAYS)).isoformat(timespec="seconds")
    recent = conn.execute(
        """
        SELECT url, title, title_norm, event_key, action, summary FROM stories
        WHERE created_at >= ? AND status IN ('picked', 'reserved', 'scheduled', 'queued', 'sent') AND url != ?
        """,
        (since, url),
    ).fetchall()
    clubs = item.get("clubs") or []
    blob = " ".join(part for part in (item.get("title"), item.get("summary")) if part)
    _, event_clubs = _day_clubs(item.get("event_key") or "")
    for previous in recent:
        if similar(norm, previous["title_norm"] or "") >= 0.84:
            return True, "title"
        if item.get("event_key") and item["event_key"] == previous["event_key"]:
            if previous["action"] == "result" and len(clubs) >= 2:
                return True, "match"
            if jaccard(norm, previous["title_norm"] or "") >= 0.4:
                return True, "event"
        prev_blob = " ".join(part for part in (previous["title"], previous["summary"]) if part)
        _, prev_clubs = _day_clubs(previous["event_key"] or "")
        people = shared_person_count(
            blob,
            prev_blob,
            left_url=item.get("url") or "",
            right_url=previous["url"] or "",
        )
        text_clubs = _post_clubs(blob)
        prev_text_clubs = _post_clubs(prev_blob)
        club_hit = bool(event_clubs & prev_clubs) or bool(set(clubs) & prev_text_clubs) or bool(text_clubs & prev_text_clubs)
        same_fact = people >= 2 or (people >= 1 and (club_hit or topic_overlap(blob, prev_blob)))
        same_number = club_hit and shared_amount(blob, prev_blob)
        if same_fact or same_number:
            return True, "player"
    return False, ""


def recent_titles(conn: sqlite3.Connection, limit: int = 12) -> list[str]:
    rows = conn.execute(
        "SELECT title FROM stories WHERE status IN ('scheduled', 'sent', 'queued') ORDER BY created_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [row["title"] for row in rows if row["title"]]


def remember_story(conn: sqlite3.Connection, item: dict, status: str) -> None:
    url = canonical_url(item["url"])
    title = item.get("title") or ""
    conn.execute(
        """
        INSERT INTO stories (url, title, title_norm, event_key, action, source_id, published_at, created_at, status, summary)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET
            title = excluded.title,
            title_norm = excluded.title_norm,
            event_key = excluded.event_key,
            action = excluded.action,
            status = excluded.status,
            created_at = excluded.created_at,
            summary = excluded.summary
        """,
        (
            url,
            title,
            title_norm(title),
            item.get("event_key") or "",
            item.get("action") or "",
            item.get("source_id") or "",
            item.get("published_at") or "",
            _now(),
            status,
            (item.get("summary") or "")[:500],
        ),
    )
    conn.commit()


def pick_story_record(conn: sqlite3.Connection, item: dict) -> bool:
    """Занимает сюжет сразу при выборе: соседние слоты пачки видят его до публикации."""
    return _insert_story(conn, item, "picked")


def reserve_story(conn: sqlite3.Connection, item: dict) -> bool:
    """Атомарно резервирует URL перед внешней отправкой. picked этого же выпуска повышается."""
    url = canonical_url(item["url"])
    cursor = conn.execute(
        "UPDATE stories SET status = 'reserved', created_at = ? WHERE url = ? AND status = 'picked'",
        (_now(), url),
    )
    conn.commit()
    if cursor.rowcount == 1:
        return True
    return _insert_story(conn, item, "reserved")


def _insert_story(conn: sqlite3.Connection, item: dict, status: str) -> bool:
    url = canonical_url(item["url"])
    title = item.get("title") or ""
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO stories
            (url, title, title_norm, event_key, action, source_id, published_at, created_at, status, summary)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            url,
            title,
            title_norm(title),
            item.get("event_key") or "",
            item.get("action") or "",
            item.get("source_id") or "",
            item.get("published_at") or "",
            _now(),
            status,
            (item.get("summary") or "")[:500],
        ),
    )
    conn.commit()
    return cursor.rowcount == 1


def forget_story(conn: sqlite3.Connection, item: dict) -> None:
    """Пост из очереди так и не вышел: история снова доступна для выпуска."""
    conn.execute(
        "DELETE FROM stories WHERE url = ? AND status IN ('reserved', 'queued', 'scheduled')",
        (canonical_url(item["url"]),),
    )
    conn.commit()


def release_story_reservation(conn: sqlite3.Connection, item: dict) -> None:
    """Сбой отправки: сюжет остаётся занятым этим выпуском (picked), но не опубликованным."""
    conn.execute(
        "UPDATE stories SET status = 'picked' WHERE url = ? AND status = 'reserved'",
        (canonical_url(item["url"]),),
    )
    conn.commit()


def _post_clubs(title: str) -> set[str]:
    from newsagent.lexicon import find_ids, load_lexicon

    return set(find_ids(title, load_lexicon().get("clubs") or []))


def post_duplicate(title: str, previous: str) -> str:
    """Сравнивает готовые посты канала: заголовок и текст, не только первую строку.

    post_player — тот же человек того же клуба (на другой день это может быть новый сюжет).
    post_topic и post_players — тот же факт или та же пара людей, даже без клуба в заголовке.
    """
    left = title_norm((title or "").split("\n", 1)[0])
    right = title_norm((previous or "").split("\n", 1)[0])
    if left and right:
        if similar(left, right) >= 0.8:
            return "post_title"
        if jaccard(left, right) >= 0.5:
            return "post_words"
    people = shared_person_count(title or "", previous or "")
    if people >= 2:
        return "post_players"
    if people >= 1 and topic_overlap(title or "", previous or ""):
        return "post_topic"
    clubs_hit = _post_clubs(title or "") & _post_clubs(previous or "")
    if people >= 1 and clubs_hit:
        return "post_player"
    if clubs_hit and shared_amount(title or "", previous or ""):
        return "post_topic"
    return ""


def channel_duplicate(plain: str, post: dict, publish_at: datetime) -> str:
    """Одни правила повтора для проверки перед оплатой картинки и перед публикацией."""
    reason = post_duplicate(plain, post["text"])
    # В другой день у того же игрока того же клуба может быть новый сюжет.
    if reason == "post_player" and post["date"].astimezone(MSK).date() != publish_at.astimezone(MSK).date():
        return ""
    return reason


def story_plain(item: dict) -> str:
    """Заголовок и первый абзац источника — прокси готового поста до копирайта."""
    title = (item.get("title") or "").strip()
    summary = (item.get("summary") or "").strip()
    lead = summary.split("\n", 1)[0].strip() if summary else ""
    return "\n".join(part for part in (title, lead) if part)


def story_channel_clash(posts: list[dict], item: dict, publish_at: datetime) -> str:
    """Сюжет из ленты уже есть в канале — отсекаем на pick_story, до копирайта и Kie."""
    plain = story_plain(item)
    if not plain:
        return ""
    for post in posts:
        reason = channel_duplicate(plain, post, publish_at)
        if reason:
            return reason
    return ""


def url_hash(url: str) -> str:
    return hashlib.sha256(canonical_url(url).encode("utf-8")).hexdigest()[:16]
