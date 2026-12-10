"""Пересчёт уже стоящих в очереди постов, когда в канале рекламы поменялось расписание."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable

from newsagent.schedule import (
    BATCH_FROM,
    MSK,
    _normalize_ads,
    day_slots,
    first_overwrites,
    in_blackout,
    overwrite_minutes,
)

CONFLICT_BEFORE_AD = timedelta(minutes=30)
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
    """Ближайшая свободная минута того же дня (и его ночи). Минуту перебития не занимаем: туда выйдет новый пост.

    Сначала обычная минута сетки не раньше исходной, потом любой свободный пятиминутный шаг.
    На завтрашнее утро пост не уезжает: новость устареет и займёт чужое окно.
    """
    floor = now.astimezone(MSK) + MOVE_FLOOR
    busy = {_key(item) for item in taken}
    moment = moment.astimezone(MSK)
    limit = datetime.combine(moment.date() + timedelta(days=1), BATCH_FROM, tzinfo=MSK)
    reserved = set(overwrite_minutes(ads))

    def free(key: datetime, *, allow_reserved: bool) -> bool:
        if key < floor or key >= limit or key in busy or conflict(key, ads):
            return False
        if not allow_reserved and (key in reserved or _near(key, reserved, NEAR)):
            return False
        return not _near(key, busy, NEAR)

    pool: dict[datetime, str] = {}
    for day in {moment.date(), now.astimezone(MSK).date()}:
        pool.update(day_slots(day, ads))
    regulars: list[datetime] = []
    for slot, reason in pool.items():
        if reason != "regular":
            continue
        slot_key = _key(slot)
        if free(slot_key, allow_reserved=False):
            regulars.append(slot_key)
    regulars.sort()
    later = [key for key in regulars if key >= moment]
    if later:
        return later[0], "regular"
    if regulars:
        return regulars[-1], "regular"
    probe = max(moment, floor).replace(second=0, microsecond=0)
    if probe.minute % 5:
        probe += timedelta(minutes=5 - (probe.minute % 5))
    fallback: datetime | None = None
    while probe < limit:
        if free(probe, allow_reserved=False):
            return probe, "regular"
        if fallback is None and free(probe, allow_reserved=True):
            fallback = probe
        probe += timedelta(minutes=5)
    if fallback is not None:
        return fallback, "regular"
    return None


Mover = Callable[[dict, datetime], tuple[bool, str]]


def crowded_overwrite(moment: datetime, ads: list, busy: set[datetime], now: datetime) -> tuple[datetime, str] | None:
    """Обычный пост рядом с перебитием отъезжает и освобождает эту минуту. Сам перебитием не становится.

    Конец паузы не двигается никогда. Из двух постов ближе 15 мин отъезжает менее важный.
    """
    key = _key(moment)
    anchors = first_overwrites(ads)
    if key in anchors:
        return None
    taken = {_key(item) for item in busy}
    minutes = overwrite_minutes(ads)
    if key not in minutes and any(abs(slot - key) < NEAR for slot in minutes):
        found = relocate(moment, ads, taken, now)
        if found:
            return found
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
        if _key(new) == _key(old):
            continue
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
