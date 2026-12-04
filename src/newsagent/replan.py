"""Пересчёт уже стоящих в очереди постов, когда в канале рекламы поменялось расписание."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable

from newsagent.schedule import (
    BATCH_FROM,
    MIN_GAP,
    MSK,
    _normalize_ads,
    day_slots,
    first_overwrites,
    in_blackout,
    overwrite_minutes,
)

CONFLICT_BEFORE_AD = timedelta(minutes=30)
CROWD = timedelta(minutes=25)
NEAR = timedelta(minutes=15)
MAX_PASSES = 3
MOVE_FLOOR = timedelta(minutes=3)


def is_overwrite(moment: datetime, ads: list) -> bool:
    return _key(moment) in overwrite_minutes(ads)


def conflict(moment: datetime, ads: list) -> str:
    """blackout — пост попадает в рекламную паузу; before_ad — обычный пост утонет под рекламой сразу после него.

    Перебитие рекламы выходит в свою минуту всегда: before_ad к нему не применяется.
    """
    moment = moment.astimezone(MSK)
    if in_blackout(moment, ads):
        return "blackout"
    if is_overwrite(moment, ads):
        return ""
    for ad in _normalize_ads(ads):
        if timedelta(0) < ad["time"] - moment < CONFLICT_BEFORE_AD:
            return "before_ad"
    return ""


def _key(moment: datetime) -> datetime:
    return moment.astimezone(MSK).replace(second=0, microsecond=0)


def _near(moment: datetime, busy: set[datetime], gap: timedelta) -> bool:
    return any(abs(moment - other) < gap for other in busy)


def relocate(moment: datetime, ads: list, taken: set[datetime], now: datetime) -> tuple[datetime, str] | None:
    """Ближайшая свободная минута того же дня (и его ночи) без конфликта: сначала не раньше исходной, потом раньше.

    Если готовых слотов сетки нет — первая минута после исходной, где нет рекламы и соседнего поста ближе 15 мин.
    На завтрашнее утро пост не уезжает: новость устареет и займёт чужое окно.
    """
    floor = now.astimezone(MSK) + MOVE_FLOOR
    busy = {_key(item) for item in taken}
    moment = moment.astimezone(MSK)
    limit = datetime.combine(moment.date() + timedelta(days=1), BATCH_FROM, tzinfo=MSK)
    anchors = first_overwrites(ads)
    pool: dict[datetime, str] = {}
    for day in {moment.date(), now.astimezone(MSK).date()}:
        pool.update(day_slots(day, ads))
    pool.update(overwrite_minutes(ads))
    candidates: list[tuple[datetime, str]] = []
    for slot, reason in pool.items():
        key = _key(slot)
        if key < floor or key >= limit or key in busy or conflict(key, ads):
            continue
        gap = MIN_GAP if reason == "regular" else (timedelta(0) if key in anchors else NEAR)
        if _near(key, busy, gap):
            continue
        candidates.append((key, reason))
    candidates.sort(key=lambda row: row[0])
    later = [row for row in candidates if row[0] >= moment]
    if later:
        return later[0]
    probe = max(moment, floor).replace(second=0, microsecond=0)
    probe += timedelta(minutes=-probe.minute % 5)
    while probe < limit:
        if not conflict(probe, ads) and not _near(probe, busy, NEAR):
            return probe, "regular"
        probe += timedelta(minutes=5)
    return candidates[-1] if candidates else None


Mover = Callable[[dict, datetime], tuple[bool, str]]


def crowded_overwrite(moment: datetime, ads: list, busy: set[datetime], now: datetime) -> tuple[datetime, str] | None:
    """Пост рядом со свободным перебитием сам становится им, а пост вплотную к соседнему — отъезжает.

    Конец паузы (первое перебитие) не двигается никогда. Добивающее перебитие едет только на свободный конец паузы.
    """
    key = _key(moment)
    anchors = first_overwrites(ads)
    if key in anchors:
        return None
    floor = now.astimezone(MSK) + MOVE_FLOOR
    taken = {_key(item) for item in busy}
    minutes = overwrite_minutes(ads)
    flexible = key not in minutes
    near = [
        (slot, reason)
        for slot, reason in minutes.items()
        if abs(slot - key) < CROWD and slot >= floor and slot not in taken and (slot in anchors or flexible)
    ]
    if near:
        return min(near, key=lambda row: (abs(row[0] - key), row[0]))
    rank = _rank(key, anchors, minutes)
    neighbours = [other for other in taken if abs(other - key) < NEAR]
    if neighbours and all(_rank(other, anchors, minutes) >= rank for other in neighbours):
        return relocate(moment, ads, taken, now)
    return None


def _rank(moment: datetime, anchors: set[datetime], minutes: dict[datetime, str]) -> int:
    """Кто важнее остаться на месте: конец паузы > добивающее перебитие > обычный пост."""
    if moment in anchors:
        return 2
    return 1 if moment in minutes else 0


def replan_pending(pending: list[dict], ads: list, taken: set[datetime], now: datetime, mover: Mover) -> list[dict]:
    """pending: [{publish_at, status, message_id, run_id}]. mover переносит пост в Telegram или в очереди бота.

    Несколько проходов: перенос одного поста может сделать тесным соседа, которого уже проверили.
    """
    busy = set(taken)
    actions: list[dict] = []
    rows = [dict(row) for row in pending]
    for _ in range(MAX_PASSES):
        before = len(actions)
        busy = _replan_pass(rows, ads, busy, now, mover, actions)
        if len(actions) == before:
            break
    return actions


def _replan_pass(rows: list[dict], ads: list, busy: set[datetime], now: datetime, mover: Mover, actions: list[dict]) -> set[datetime]:
    for row in sorted(rows, key=lambda item: item["publish_at"]):
        if row.get("_stuck"):
            continue
        old = row["publish_at"]
        why = conflict(old, ads)
        free = {item for item in busy if _key(item) != _key(old)}
        if why:
            found = relocate(old, ads, free, now)
        else:
            found = crowded_overwrite(old, ads, free, now)
            why = "crowded" if found else ""
        if not why:
            continue
        if not found:
            row["_stuck"] = True
            actions.append({"from": old, "to": None, "why": why, "status": "no_slot", "run_id": row.get("run_id")})
            continue
        new, reason = found
        ok, detail = mover({key: value for key, value in row.items() if not key.startswith("_")}, new)
        actions.append(
            {
                "from": old,
                "to": new,
                "reason": reason,
                "why": why,
                "status": "moved" if ok else "failed",
                "detail": detail,
                "run_id": row.get("run_id"),
            }
        )
        if ok:
            busy = {item for item in busy if _key(item) != _key(old)} | {new}
            row["publish_at"] = new
        else:
            row["_stuck"] = True
    return busy
