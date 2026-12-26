"""Отложенный вебхук ровно на минуту подготовки поста.

Cursor Automation не умеет разовый запуск «сегодня в 13:07»: cron либо крутится
весь день, либо не знает минут, которые сетка выберет утром. QStash хранит один
HTTP-вызов до unix-времени и тогда будит тот же вебхук Automation.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from newsagent.runtime import channel_env, profile_id, iso, now_msk
from newsagent.sender import safe_error

QSTASH_PUBLISH = "https://qstash.upstash.io/v2/publish/"
QSTASH_LOGS = "https://qstash.upstash.io/v2/logs?count=100"
# Дедуп QStash живёт 10 минут. Прогон через полчаса снова публикует ту же минуту,
# и в срок приходит пачка одинаковых вебхуков. Уже ждущее сообщение не дублируем.
_PENDING_STATES = {"CREATED", "ACTIVE", "RETRY"}
_LOG_PAGES = 20


def arm_wakes(moments: list[datetime]) -> dict:
    """Поставить пробуждение на каждую будущую минуту. Без секретов день не ломает."""
    now = now_msk()
    # Даже за несколько секунд до срока slots_due ещё не взял пост.
    future = sorted({item.astimezone(now.tzinfo).replace(microsecond=0) for item in moments if item > now})
    planned = [iso(item) for item in future]
    if not future:
        return {"scheduler": "none", "wakes": []}
    webhook = channel_env("CURSOR_AUTOMATION_WEBHOOK_URL")
    hook_token = channel_env("CURSOR_AUTOMATION_WEBHOOK_TOKEN")
    qstash = os.environ.get("QSTASH_TOKEN", "").strip()
    if not webhook or not hook_token or not qstash:
        return {
            "scheduler": "unarmed",
            "wakes": planned,
            "detail": "нет QSTASH_TOKEN или вебхука Automation: следующие посты сами не проснутся",
        }
    try:
        waiting = _pending_stamps(qstash)
    except Exception as exc:  # noqa: BLE001
        return {
            "scheduler": "failed",
            "wakes": planned,
            "detail": f"журнал QStash не прочитан, повторно будильники не ставлю: {_public_error(exc)}",
        }
    armed: list[str] = []
    failed: list[dict] = []
    for moment in future:
        if _stamp(moment) in waiting:
            armed.append(iso(moment))
            continue
        try:
            _publish(qstash, webhook, hook_token, moment)
        except Exception as exc:  # noqa: BLE001
            failed.append({"at": iso(moment), "detail": _public_error(exc)})
            continue
        armed.append(iso(moment))
    if armed and not failed:
        status = "armed"
    elif armed:
        status = "partial"
    else:
        status = "failed"
    payload = {"scheduler": status, "wakes": planned, "armed": armed}
    if failed:
        payload["failed"] = failed
    return payload


def _stamp(moment: datetime) -> str:
    return moment.astimezone(now_msk().tzinfo).strftime("%Y%m%dT%H%M")


def _body_stamp(body: object) -> str:
    raw = body
    if isinstance(raw, str):
        try:
            raw = base64.b64decode(raw, validate=True)
        except Exception:
            raw = raw.encode("utf-8")
    if not isinstance(raw, (bytes, bytearray)):
        return ""
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("source", "wake") != "wake":
            return ""
        if payload.get("profile", "football") != profile_id():
            return ""
        moment = datetime.fromisoformat(str(payload.get("prepare_at") or ""))
        if moment.tzinfo is None:
            return ""
    except (ValueError, TypeError, json.JSONDecodeError):
        return ""
    return _stamp(moment)


def _log_rows(qstash: str) -> list[dict]:
    """Все страницы журнала: первая сотня событий не покрывает утренние CREATED."""
    rows: list[dict] = []
    cursor = ""
    for _ in range(_LOG_PAGES):
        url = QSTASH_LOGS
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor)
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {qstash}"})
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode())
        batch = payload.get("events") or payload.get("logs") or []
        rows.extend(item for item in batch if isinstance(item, dict))
        cursor = str(payload.get("cursor") or "")
        if not batch or not cursor:
            break
    return rows


def _pending_stamps(qstash: str) -> set[str]:
    """Минуты, на которые сообщение ещё не доставлено и не отменено."""
    latest: dict[str, dict] = {}
    webhook = channel_env("CURSOR_AUTOMATION_WEBHOOK_URL")
    for row in _log_rows(qstash):
        if webhook and row.get("destination") and row["destination"] != webhook:
            continue
        message_id = str(row.get("messageId") or "")
        if not message_id:
            continue
        try:
            stamp = int(row.get("time") or 0)
            int(row.get("nextDeliveryTime") or 0)
        except (ValueError, TypeError, OverflowError):
            continue
        previous = latest.get(message_id)
        if previous is None or stamp >= int(previous.get("time") or 0):
            latest[message_id] = row
    now_ms = int(now_msk().timestamp() * 1000)
    found: set[str] = set()
    for row in latest.values():
        if str(row.get("state")) not in _PENDING_STATES:
            continue
        due = int(row.get("nextDeliveryTime") or 0)
        if due and due < now_ms - 120_000:
            continue
        stamp = _body_stamp(row.get("body"))
        if stamp:
            found.add(stamp)
    return found


def _publish(qstash: str, webhook: str, hook_token: str, moment: datetime) -> None:
    stamp = moment.astimezone(now_msk().tzinfo).strftime("%Y%m%dT%H%M")
    if profile_id() != "football":
        stamp = f"{profile_id()}-{stamp}"
    # При переносе аккаунта старый URL не должен поглотить будильник для нового.
    stamp += "-" + hashlib.sha256(webhook.encode()).hexdigest()[:16]
    body = json.dumps(
        {"source": "wake", "prepare_at": iso(moment), "profile": profile_id()},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        QSTASH_PUBLISH + webhook,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {qstash}",
            "Content-Type": "application/json",
            "Upstash-Not-Before": str(int(moment.timestamp())),
            "Upstash-Deduplication-Id": f"news-wake-{stamp}",
            "Upstash-Retries": "0",
            "Upstash-Forward-Authorization": f"Bearer {hook_token}",
            "Upstash-Forward-Content-Type": "application/json",
            "Upstash-Forward-Idempotency-Key": f"news-wake-{stamp}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            if response.status not in {200, 201, 202}:
                raise RuntimeError(f"qstash http {response.status}")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"qstash http {exc.code}") from exc


def _public_error(exc: Exception) -> str:
    text = safe_error(exc)
    for name in ("QSTASH_TOKEN", "CURSOR_AUTOMATION_WEBHOOK_TOKEN", "CURSOR_AUTOMATION_WEBHOOK_URL"):
        secret = channel_env(name)
        if secret:
            text = text.replace(secret, "[redacted]")
    return text
