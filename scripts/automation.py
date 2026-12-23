#!/usr/bin/env python3
"""Вход Cursor. Профиль задаёт окружение или фиксированная инструкция конкретной Automation."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from newsagent.ads import payload_from_body  # noqa: E402
from newsagent.channel import load  # noqa: E402
from newsagent.runtime import load_dotenv, profile_id  # noqa: E402
from ingest_ad import accept_payload, store_ad  # noqa: E402


def select(expected: str | None) -> str:
    load_dotenv()
    if expected:
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", expected):
            raise ValueError("Некорректное имя профиля")
        if os.environ.setdefault("TGNEWS_PROFILE", expected).strip() != expected:
            raise ValueError("Профиль запуска отличается от окружения")
    name = profile_id()
    if expected and expected != name:
        raise ValueError("Уже активен другой профиль")
    load()
    return name


def bind_checkout(name: str) -> None:
    """Только для изолированной VM, где следующие команды агента запускают другие shell."""
    path = ROOT / ".tgnews-profile.local"
    try:
        with path.open("x", encoding="utf-8") as pin:
            pin.write(name + "\n")
    except FileExistsError:
        if path.read_text(encoding="utf-8").strip() != name:
            raise ValueError("У этой рабочей копии уже есть другой профиль")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", help="Фиксированное имя из инструкции Automation")
    parser.add_argument("--bind", action="store_true", help="Закрепить за отдельной рабочей копией Cloud")
    parser.add_argument("--event", action="store_true", help="Получить полное тело вебхука со stdin")
    parser.add_argument("--check", action="store_true", help="Проверить маршрут без записи, Telegram и запуска дня")
    args = parser.parse_args()
    try:
        name = select(args.profile)
        payload = None
        if args.event:
            raw = sys.stdin.read(128001).strip()
            if not raw or len(raw) > 128000:
                raise ValueError("Пустое или слишком большое событие")
            if raw.startswith(("{", "[")) and not isinstance(json.loads(raw), dict):
                raise ValueError("Требуется объект события")
            payload = payload_from_body(raw)
            if not payload or not accept_payload(payload):
                print(json.dumps({"stage": "day", "status": "idle", "reason": "foreign_event", "profile": name}))
                return 2
        if args.check:
            print(json.dumps({"status": "ok", "profile": name, "event": bool(payload)}))
            return 0
        if args.bind:
            if not args.profile:
                raise ValueError("--bind требует фиксированного --profile")
            bind_checkout(name)
        if payload:
            store_ad(payload)
        return subprocess.call([sys.executable, str(ROOT / "scripts/pipeline.py"), "day", "--compact"], cwd=ROOT)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"stage": "day", "status": "invalid_event_or_profile", "error": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
