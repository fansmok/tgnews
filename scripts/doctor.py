#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import importlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.runtime import publication_allowed, channel_env, env_key, memory_dir, profile_id, clock_status, load_dotenv, now_msk, repo_root  # noqa: E402

REQUIRED_DIRS = [
    "agents",
    "skills",
    ".cursor/agents",
    ".cursor/skills",
    "shared",
    "scripts",
    "src/newsagent",
    "memory",
    "memory/runs",
]
ENV_REQUIRED = ["TELEGRAM_BOT_TOKEN", "NEWS_CHANNEL_ID", "ADS_CHANNEL"]
ENV_OPTIONAL = [
    "TELEGRAM_API_ID",
    "TELEGRAM_API_HASH",
    "TELEGRAM_STRING_SESSION",
    "PUBLISH_ALLOW",
    "PUBLISH_BACKEND",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "KIE_API_KEY",
    "KIE_MODEL",
]


def tree_hash(path: Path) -> str:
    digest = hashlib.sha256()
    if not path.exists():
        return ""
    for file_path in sorted(item for item in path.rglob("*") if item.is_file()):
        digest.update(file_path.relative_to(path).as_posix().encode())
        digest.update(file_path.read_bytes())
    return digest.hexdigest()


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="Локальная проверка файлов без подключения к аккаунту")
    mode.add_argument("--production", action="store_true", help="проверить настройки дневного выпуска без отправки постов")
    args = parser.parse_args()
    root = repo_root()
    errors = 0
    warnings = 0

    if sys.version_info < (3, 10):
        print("ERROR python >= 3.10 required")
        errors += 1
    else:
        print(f"OK python {sys.version.split()[0]}")

    for name in ("httpx", "feedparser", "bs4", "PIL", "lxml", "telethon"):
        try:
            importlib.import_module(name)
            print(f"OK dependency {name}")
        except ImportError:
            print(f"ERROR dependency {name} missing")
            errors += 1

    try:
        from newsagent.channel import load
        load()
        channel_env("NEWS_CHANNEL_ID")
        channel_env("ADS_CHANNEL")
        print(f"OK profile {profile_id()}")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"ERROR profile {exc}")
        return 1
    for relative in REQUIRED_DIRS:
        if (root / relative).exists():
            print(f"OK dir {relative}")
        else:
            print(f"ERROR dir {relative} missing")
            errors += 1

    for left, right in (("agents", ".cursor/agents"), ("skills", ".cursor/skills")):
        if tree_hash(root / left) == tree_hash(root / right) and tree_hash(root / left):
            print(f"OK sync {left}")
        else:
            print(f"ERROR sync {left} != {right}; run python3 scripts/sync_cursor_tree.py")
            errors += 1

    try:
        memory_dir(root).mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=memory_dir(root), prefix=".write-probe-") as probe:
            probe.write(b"ok")
        print("OK memory writable")
    except OSError:
        print("ERROR memory is not writable")
        errors += 1

    env_path = root / ".env"
    if env_path.exists():
        mode = env_path.stat().st_mode & 0o777
        if mode & 0o077:
            print(f"WARN .env permissions are {mode:o}; expected 600")
            warnings += 1
        else:
            print("OK .env permissions 600")

    try:
        from zoneinfo import ZoneInfo

        ZoneInfo("Europe/Moscow")
        print("OK timezone Europe/Moscow")
    except Exception:  # noqa: BLE001
        print("ERROR timezone Europe/Moscow")
        errors += 1

    if args.offline:
        print("OK offline checks only")
    else:
        status = clock_status()
        moment = now_msk().isoformat(timespec="seconds")
        if status == "ok":
            print(f"OK clock Moscow {moment}")
        elif status == "corrected":
            print(f"OK clock corrected, Moscow {moment}")
        else:
            print(f"WARN clock unverified, system Moscow {moment}")
            warnings += 1

    for name in ENV_REQUIRED:
        if channel_env(name):
            print(f"OK env {env_key(name)} configured")
        else:
            print(f"WARN env {env_key(name)} missing")
            warnings += 1
    for name in ENV_OPTIONAL:
        state = "configured" if channel_env(name) else "missing"
        print(f"OK env {env_key(name)} {state}")

    try:
        from newsagent.kie_jobs import FluxUnavailable, check_redis

        if check_redis(connect=args.production):
            print("OK Kie shared reservation" + (" PING" if args.production else " configured"))
        elif args.production or channel_env("CURSOR_AUTOMATION_WEBHOOK_URL"):
            print("WARN Kie защищена только на одном диске. Для разных VM нужны KIE_REDIS_REST_URL и KIE_REDIS_REST_TOKEN")
            warnings += 1
        else:
            print("OK Kie local reservation")
    except FluxUnavailable as exc:
        print(f"ERROR {exc}")
        errors += 1

    catalog = root / "shared" / "emoji-catalog.json"
    try:
        import json

        items = json.loads(catalog.read_text(encoding="utf-8")).get("items") or []
        if items:
            print(f"OK emoji catalog items={len(items)}")
        else:
            print("WARN emoji catalog is empty; run python3 scripts/sync_emoji.py")
            warnings += 1
    except (OSError, ValueError):
        print("ERROR emoji catalog is not valid json")
        errors += 1

    try:
        from PIL import ImageFont
        from newsagent.channel import brand as channel_brand, check_reference, sources, visual

        check_reference("stadium")
        for style in visual().get("references", {}):
            try:
                check_reference(style)
                print(f"OK reference {style}")
            except (OSError, KeyError, ValueError, TypeError):
                print(f"WARN reference {style} unavailable, using default")
                warnings += 1
        brand = channel_brand()
        from newsagent.telegram_ids import is_private, source_address
        rows = sources().get("telegram_channels") or []
        private = [s for s in rows if s.get("enabled", True) and is_private(s["handle"])]
        print(f"OK Telegram sources {len(rows)}, private={len(private)}")
        for row in private:
            try:
                source_address(row["handle"])
            except ValueError as exc:
                blocking = args.production or (not args.offline and len(private) == len(rows))
                print(f"{'ERROR' if blocking else 'WARN'} {exc}")
                if blocking:
                    errors += 1
                else:
                    warnings += 1
        if private and not all(channel_env(k) for k in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_STRING_SESSION")):
            if (not args.offline and len(private) == len(rows)) or args.production:
                print("ERROR закрытые источники требуют Telethon")
                errors += 1
            else:
                print("WARN без Telethon доступны только открытые источники")
                warnings += 1
        for font in brand["fonts"].values():
            ImageFont.truetype(str(root / font), 20)
        if not visual()["footer"].strip():
            raise ValueError("empty footer")
        print("OK brand reference, fonts and footer")
    except (ImportError, OSError, TypeError, ValueError, KeyError) as exc:
        print(f"ERROR brand assets {type(exc).__name__}")
        errors += 1

    backend = os.environ.get("PUBLISH_BACKEND", "user").strip() or "user"
    live = publication_allowed()
    print(f"OK publishing {'enabled' if live else 'dry_run'}, backend={backend}")
    if not args.offline and live and not args.production:
        from newsagent.telegram_ids import private_id
        if any(private_id(channel_env(key)) for key in ("ADS_CHANNEL", "NEWS_CHANNEL_ID")):
            from newsagent.sender import user_ready
            if not user_ready():
                print("ERROR для закрытого канала в автоматическом выпуске нужна сессия Telethon")
                errors += 1
    if profile_id() != "football" and live and not args.production and not args.offline:
        for name in ("NEWS_CHANNEL_ID", "ADS_CHANNEL"):
            if not channel_env(name):
                print(f"ERROR publishing requires {env_key(name)}")
                errors += 1
    if args.production:
        for name in ("NEWS_CHANNEL_ID", "ADS_CHANNEL", "TELEGRAM_API_ID", "TELEGRAM_API_HASH",
                     "TELEGRAM_STRING_SESSION", "KIE_API_KEY", "GEMINI_API_KEY"):
            if not channel_env(name):
                print(f"ERROR production requires {env_key(name)}")
                errors += 1
        if backend != "user":
            print("ERROR scheduled posts require PUBLISH_BACKEND=user")
            errors += 1
        if not all(channel_env(key) for key in
                   ("QSTASH_TOKEN", "CURSOR_AUTOMATION_WEBHOOK_URL", "CURSOR_AUTOMATION_WEBHOOK_TOKEN")):
            print("WARN QStash not configured, later slots need an external scheduler")
            warnings += 1
    if not args.offline and backend == "user" and channel_env("TELEGRAM_STRING_SESSION"):
        try:
            proc = subprocess.run(
                [sys.executable, str(root / "scripts" / "telethon_ping.py"), *(["--access"] if args.production else [])],
                cwd=str(root), capture_output=True, text=True, timeout=90,
            )
            if args.production:
                for line in proc.stdout.splitlines():
                    if line.startswith(("OK ", "ERROR ")):
                        print(line)
            connected = proc.returncode == 0
        except subprocess.TimeoutExpired:
            connected = False
        if connected:
            print("OK telethon")
        elif args.production:
            print("ERROR check Telethon session and connectivity")
            errors += 1
        else:
            print("WARN check Telethon session and connectivity")
            warnings += 1

    print(f"SUMMARY errors={errors} warnings={warnings}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
