"""Очередь бота на точную минуту: Bot API не умеет отложку, поэтому пост держит демон и шлёт в publish_at."""
from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from newsagent.runtime import memory_dir, iso, parse_iso, read_json, repo_root, write_json

LATE_SEND = timedelta(minutes=20)


def path() -> Path:
    return memory_dir(repo_root()) / "outbox.json"


def load() -> list[dict]:
    file_path = path()
    if not file_path.exists():
        return []
    return read_json(file_path).get("items") or []


def save(items: list[dict]) -> None:
    cutoff = datetime.now().astimezone() - timedelta(days=2)
    kept = [item for item in items if item.get("status") == "queued" or parse_iso(item["publish_at"]) >= cutoff]
    write_json(path(), {"items": kept})


def enqueue(run_dir: str, publish_at: datetime, reason: str, url: str) -> dict:
    with _exclusive(blocking=True):
        return _enqueue(run_dir, publish_at, reason, url)


def _enqueue(run_dir: str, publish_at: datetime, reason: str, url: str) -> dict:
    items = [item for item in load() if not (item.get("run_dir") == run_dir and item.get("status") == "queued")]
    entry = {
        "run_dir": run_dir,
        "publish_at": iso(publish_at),
        "reason": reason,
        "url": url,
        "status": "queued",
        "queued_at": iso(datetime.now().astimezone()),
    }
    items.append(entry)
    save(items)
    return entry


def queued_runs() -> set[str]:
    return {Path(item["run_dir"]).name for item in load() if item.get("status") == "queued"}


def reschedule(old: datetime, new: datetime) -> bool:
    with _exclusive(blocking=True):
        return _reschedule(old, new)


def _reschedule(old: datetime, new: datetime) -> bool:
    items = load()
    changed = False
    for item in items:
        if item.get("status") == "queued" and parse_iso(item["publish_at"]) == old:
            item["replanned_from"] = item["publish_at"]
            item["publish_at"] = iso(new)
            changed = True
    if changed:
        save(items)
    return changed


Sender = Callable[[dict], tuple[str, str]]


@contextmanager
def _exclusive(blocking: bool = False):
    """Один отправитель за раз: демон и gate не должны отправить пост дважды."""
    lock_path = path().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def dispatch(now_fn: Callable[[], datetime], sender: Sender, lead_seconds: float = 0, blocked: Callable[[datetime], bool] | None = None) -> list[dict]:
    """Шлёт всё, чему пора. lead_seconds — сколько можно подождать внутри вызова, чтобы попасть ровно в минуту.

    sender(entry) -> (status, detail), status sent | failed.
    blocked(now) -> True, если сейчас рекламная пауза: тогда пост ждёт пересчёта replan.
    """
    with _exclusive() as owner:
        if not owner:
            return []
        return _dispatch(now_fn, sender, lead_seconds, blocked)


def _dispatch(now_fn: Callable[[], datetime], sender: Sender, lead_seconds: float, blocked: Callable[[datetime], bool] | None) -> list[dict]:
    results: list[dict] = []
    items = load()
    now = now_fn()
    due = sorted(
        (item for item in items if item.get("status") == "queued" and parse_iso(item["publish_at"]) <= now + timedelta(seconds=lead_seconds)),
        key=lambda item: item["publish_at"],
    )
    for item in due:
        target = parse_iso(item["publish_at"])
        wait = (target - now_fn()).total_seconds()
        if wait > 0:
            time.sleep(wait)
        now = now_fn()
        if now - target > LATE_SEND:
            item.update({"status": "missed", "detail": f"очередь не отправила вовремя: опоздание {int((now - target).total_seconds() // 60)} мин"})
        elif blocked and blocked(now):
            item["detail"] = "рекламная пауза: ждёт пересчёта"
            continue
        else:
            status, detail = sender(item)
            item.update({"status": status, "detail": detail, "sent_at": iso(now)})
        results.append(dict(item))
    if due:
        save(items)
    return results


def max_wait_seconds() -> int:
    try:
        return max(0, int(os.environ.get("PUBLISH_MAX_WAIT_SEC", "0")))
    except ValueError:
        return 0
