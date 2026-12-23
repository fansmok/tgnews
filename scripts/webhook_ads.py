#!/usr/bin/env python3
"""Webhook канала рекламы.

Новый или отредактированный пост расписания → `memory/ads-inbox.json` → пересчёт уже готовых постов
(`newsagent.ads_watch.sync`) → `pipeline.py gate`. Фоновый поток шлёт очередь бота ровно в минуту.
"""
from __future__ import annotations

import hmac
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.ads_watch import adopt_channel, current_ads, flush_outbox, sync  # noqa: E402
from newsagent.channels import messages_from_updates, remember_updates  # noqa: E402
from newsagent.sender import safe_error  # noqa: E402
from newsagent.runtime import channel_env, profile_id, load_dotenv  # noqa: E402

REACT = threading.Lock()
OUTBOX_TICK = 20


def trigger_preflight() -> str | None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "pipeline.py"), "gate"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode == 1:
        print(f"[ADS WEBHOOK] gate error: {proc.stdout.strip() or proc.stderr.strip()}", file=sys.stderr, flush=True)
        return None
    return proc.stdout.strip()


def react() -> None:
    """Пересчёт и gate по одному: два поста рекламы подряд не запускают два параллельных выпуска."""
    with REACT:
        try:
            adopt_channel()
        except Exception as exc:  # noqa: BLE001
            print(f"[ADS WEBHOOK] отложка канала не прочитана: {safe_error(exc)}", file=sys.stderr, flush=True)
        try:
            items, reader = current_ads()
            result = sync(items, reader=reader, force=True)
            for move in result["moves"]:
                print(f"[ADS WEBHOOK] {move['status']}: {move['from']} -> {move['to']} ({move['why']})", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[ADS WEBHOOK] replan error: {safe_error(exc)}", file=sys.stderr, flush=True)
        print(f"[ADS WEBHOOK] gate: {trigger_preflight()}", flush=True)


def outbox_loop() -> None:
    while True:
        try:
            for item in flush_outbox(lead_seconds=OUTBOX_TICK + 5):
                print(f"[ADS WEBHOOK] outbox {item['status']}: {item['publish_at']}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[ADS WEBHOOK] outbox error: {safe_error(exc)}", file=sys.stderr, flush=True)
        time.sleep(OUTBOX_TICK)


def authorized(headers) -> bool:
    secret = channel_env("WEBHOOK_SECRET")
    if not secret:
        return profile_id() == "football"
    return hmac.compare_digest(headers.get("X-Telegram-Bot-Api-Secret-Token", ""), secret)


class AdsWebhookHandler(BaseHTTPRequestHandler):
    def _reply(self, code: int, payload: dict) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode() + b"\n")

    def do_GET(self):
        if self.path in ("/", "/health"):
            self._reply(200, {"status": "ok", "service": "ads-webhook"})
            return
        self._reply(404, {"ok": False})

    def do_POST(self):
        if not authorized(self.headers):
            self._reply(403, {"ok": False})
            return
        channel = channel_env("ADS_CHANNEL")
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:  # noqa: BLE001
            payload = {}

        if not isinstance(payload, dict):
            self._reply(400, {"ok": False})
            return
        if "profile" in payload and payload["profile"] != profile_id():
            self._reply(200, {"status": "ignored"})
            return
        if self.path == "/trigger":
            threading.Thread(target=react, daemon=True).start()
            self._reply(200, {"status": "triggered"})
            return

        fresh, _ = messages_from_updates(payload if "result" in payload else {"result": [payload]}, channel)
        if fresh:
            remember_updates(fresh)
            print(f"[ADS WEBHOOK] пост рекламы ({len(fresh)}): пересчитываю расписание", flush=True)
            threading.Thread(target=react, daemon=True).start()
        self._reply(200, {"ok": True})

    def log_message(self, format, *args):
        sys.stderr.write(f"[ADS WEBHOOK] {format % args}\n")


def main() -> int:
    load_dotenv()
    port = int(os.environ.get("WEBHOOK_PORT", "8080"))
    threading.Thread(target=outbox_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", port), AdsWebhookHandler)
    print(f"[ADS WEBHOOK] Server running on port {port}...", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[ADS WEBHOOK] Stopping server...", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
