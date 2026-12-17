"""Отложенный вебхук ровно на минуту подготовки поста.

Cursor Automation не умеет разовый запуск «сегодня в 13:07»: cron либо крутится
весь день, либо не знает минут, которые сетка выберет утром. QStash хранит один
HTTP-вызов до unix-времени и тогда будит тот же вебхук Automation.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from newsagent.runtime import iso, now_msk
from newsagent.sender import safe_error

QSTASH_PUBLISH = "https://qstash.upstash.io/v2/publish/"
# Ближе этого запаса откладывать незачем: текущий прогон уже идёт.
ARM_GAP = timedelta(seconds=30)


def arm_wakes(moments: list[datetime]) -> dict:
    """Поставить пробуждение на каждую будущую минуту. Без секретов день не ломает."""
    now = now_msk()
    future = sorted({item.astimezone(now.tzinfo).replace(microsecond=0) for item in moments if item > now + ARM_GAP})
    planned = [iso(item) for item in future]
    if not future:
        return {"scheduler": "none", "wakes": []}
    webhook = os.environ.get("CURSOR_AUTOMATION_WEBHOOK_URL", "").strip()
    hook_token = os.environ.get("CURSOR_AUTOMATION_WEBHOOK_TOKEN", "").strip()
    qstash = os.environ.get("QSTASH_TOKEN", "").strip()
    if not webhook or not hook_token or not qstash:
        return {
            "scheduler": "unarmed",
            "wakes": planned,
            "detail": "нет QSTASH_TOKEN или вебхука Automation: следующие посты сами не проснутся",
        }
    armed: list[str] = []
    failed: list[dict] = []
    for moment in future:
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


def _publish(qstash: str, webhook: str, hook_token: str, moment: datetime) -> None:
    stamp = moment.astimezone(now_msk().tzinfo).strftime("%Y%m%dT%H%M")
    body = json.dumps(
        {"source": "wake", "prepare_at": iso(moment)},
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
        secret = os.environ.get(name, "")
        if secret:
            text = text.replace(secret, "[redacted]")
    return text
