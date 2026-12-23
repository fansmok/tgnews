#!/usr/bin/env bash
# Проверка слота без Cursor (0 токенов).
# exit 0 + JSON status=ready  → один раз зовём webhook/уведомление, дальше выпуск делает Agent.
# exit 2 + status=idle        → слот рано, ничего не делать.
# exit 1                      → ошибка gate (смотри лог).
# Повтор того же publish_at webhook не шлёт: слот остаётся ready десятки минут.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="${NEWS_AGENT_PYTHON:-python3}"
cd "$ROOT"

# Читаем из профиля те же адреса и каталог памяти, что и pipeline.py.
settings="$(PYTHONPATH="$ROOT/src" "$PYTHON" - <<'PYTHON'
import shlex
from newsagent.runtime import channel_env, memory_dir, profile_id, repo_root
print("PROFILE=" + shlex.quote(profile_id()))
print("MEMORY=" + shlex.quote(str(memory_dir(repo_root()))))
for var, key in (("WEBHOOK_URL", "CURSOR_AUTOMATION_WEBHOOK_URL"),
                 ("WEBHOOK_TOKEN", "CURSOR_AUTOMATION_WEBHOOK_TOKEN"), ("NOTIFY", "NEWS_AGENT_NOTIFY_CMD")):
    print(var + "=" + shlex.quote(channel_env(key)))
PYTHON
)"
eval "$settings"
LOG="${NEWS_AGENT_GATE_LOG:-$MEMORY/cron-gate.log}"
STATE="${NEWS_AGENT_GATE_STATE:-$MEMORY/cron-gate.state}"
mkdir -p "$(dirname "$LOG")" "$(dirname "$STATE")"

stamp="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
# set -e вместе с «|| true» затирает код gate. Код нужен: 0 ready, 2 idle, 1 ошибка.
set +e
line="$("$PYTHON" scripts/pipeline.py gate 2>&1 | tail -1)"
code=$?
set -e

publish_at=""
if [[ $code -eq 0 ]]; then
  publish_at="$(printf '%s' "$line" | python3 -c 'import json,sys
try:
    data = json.loads(sys.stdin.read())
    slots = data.get("slots") or []
    print(",".join(item["publish_at"] for item in slots) or data.get("publish_at") or "")
except Exception:
    print("")')"
fi

signaled="no"
if [[ $code -eq 0 && -n "$publish_at" && -f "$STATE" && "$(cat "$STATE")" == "$publish_at" ]]; then
  signaled="skip"
elif [[ $code -eq 0 && -n "$publish_at" ]]; then
  delivered=0
  if [[ -n "$NOTIFY" ]]; then
    eval "$NOTIFY" || echo "[$stamp] notify_failed" >>"$LOG"
  fi
  if [[ -n "$WEBHOOK_URL" && -n "$WEBHOOK_TOKEN" ]]; then
    set +e
    printf '%s' "$line" | TGNEWS_PROFILE="$PROFILE" CURSOR_AUTOMATION_WEBHOOK_URL="$WEBHOOK_URL" CURSOR_AUTOMATION_WEBHOOK_TOKEN="$WEBHOOK_TOKEN" python3 -c '
import os, sys, urllib.request, json
req = urllib.request.Request(
    os.environ["CURSOR_AUTOMATION_WEBHOOK_URL"],
    data=json.dumps({**json.load(sys.stdin), "source": "gate", "profile": os.environ["TGNEWS_PROFILE"]}).encode(),
    method="POST",
    headers={
        "Authorization": "Bearer " + os.environ["CURSOR_AUTOMATION_WEBHOOK_TOKEN"],
        "Content-Type": "application/json",
    },
)
try:
    with urllib.request.urlopen(req, timeout=30) as resp:
        if resp.status < 200 or resp.status >= 300:
            raise SystemExit(1)
except Exception:
    raise SystemExit(1)
'
    hook=$?
    set -e
    if [[ $hook -eq 0 ]]; then
      delivered=1
      echo "[$stamp] webhook_ok" >>"$LOG"
    else
      echo "[$stamp] webhook_failed" >>"$LOG"
    fi
  elif [[ -n "$NOTIFY" ]]; then
    delivered=1
  fi
  if [[ $delivered -eq 1 ]]; then
    printf '%s' "$publish_at" >"$STATE"
    signaled="yes"
  fi
fi

{
  echo "[$stamp] exit=$code signaled=$signaled $line"
} >>"$LOG"

exit "$code"
