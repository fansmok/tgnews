"""Пересчёт уже стоящих в очереди постов, когда в канале рекламы поменялось расписание."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable

from newsagent.schedule import MSK, _normalize_ads, day_slots, in_blackout, overwrite_slots

CONFLICT_BEFORE_AD = timedelta(minutes=30)
MOVE_FLOOR = timedelta(minutes=3)


def is_overwrite(moment: datetime, ads: list) -> bool:
    key = _key(moment)
    return any(_key(slot) == key for ad in _normalize_ads(ads) for slot, _reason in overwrite_slots(ad))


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


def relocate(moment: datetime, ads: list, taken: set[datetime], now: datetime) -> tuple[datetime, str] | None:
    """Ближайший свободный слот сетки без конфликта. Сначала не раньше исходного времени, потом любой будущий."""
    floor = now.astimezone(MSK) + MOVE_FLOOR
    busy = {_key(item) for item in taken}
    moment = moment.astimezone(MSK)
    candidates: list[tuple[datetime, str]] = []
    for day in sorted({moment.date(), now.astimezone(MSK).date(), moment.date() + timedelta(days=1)}):
        for slot, reason in day_slots(day, ads):
            if slot < floor or _key(slot) in busy or conflict(slot, ads):
                continue
            candidates.append((slot, reason))
    candidates.sort(key=lambda row: row[0])
    later = [row for row in candidates if row[0] >= moment]
    if later:
        return later[0]
    return candidates[0] if candidates else None


Mover = Callable[[dict, datetime], tuple[bool, str]]


def replan_pending(pending: list[dict], ads: list, taken: set[datetime], now: datetime, mover: Mover) -> list[dict]:
    """pending: [{publish_at, status, message_id, run_id}]. mover переносит пост в Telegram или в очереди бота."""
    busy = set(taken)
    actions: list[dict] = []
    for row in pending:
        old = row["publish_at"]
        why = conflict(old, ads)
        if not why:
            continue
        free = {item for item in busy if _key(item) != _key(old)}
        found = relocate(old, ads, free, now)
        if not found:
            actions.append({"from": old, "to": None, "why": why, "status": "no_slot", "run_id": row.get("run_id")})
            continue
        new, reason = found
        ok, detail = mover(row, new)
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
    return actions
