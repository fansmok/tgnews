#!/usr/bin/env bash
# Ручной запуск только той Automation, которая настроена для этого профиля.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PYTHONPATH="$ROOT/src" "${NEWS_AGENT_PYTHON:-python3}" - "$@" <<'PY'
import json
import sys
import urllib.request
from newsagent.runtime import profile_id, channel_env, env_key
from newsagent.channel import load

load()
url = channel_env("CURSOR_AUTOMATION_WEBHOOK_URL")
token = channel_env("CURSOR_AUTOMATION_WEBHOOK_TOKEN")
if not url or not token:
    sys.exit("Нужны " + env_key("CURSOR_AUTOMATION_WEBHOOK_URL") + " и " + env_key("CURSOR_AUTOMATION_WEBHOOK_TOKEN"))
body = {"source": "manual", "profile": profile_id()}
if len(sys.argv) > 1:
    body["context"] = sys.argv[1]
try:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        if not 200 <= response.status < 300:
            sys.exit("webhook_failed")
        print("webhook_ok", profile_id(), response.status)
except Exception as exc:
    sys.exit("webhook_failed " + type(exc).__name__)
PY
