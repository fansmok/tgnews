#!/usr/bin/env bash
# Ручной запуск Cloud Automation (тот же webhook, что Make → Cursor).
# В .env на Mac (не в git): CURSOR_AUTOMATION_WEBHOOK_URL и CURSOR_AUTOMATION_WEBHOOK_TOKEN.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source <(python3 - "$ROOT/.env" <<'PY'
import shlex, sys
from pathlib import Path
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    raw = line.strip()
    if not raw or raw.startswith("#") or "=" not in raw:
        continue
    key, value = raw.split("=", 1)
    key = key.strip()
    if key not in ("CURSOR_AUTOMATION_WEBHOOK_URL", "CURSOR_AUTOMATION_WEBHOOK_TOKEN"):
        continue
    value = value.strip().strip("\"'")
    print(f"export {key}={shlex.quote(value)}")
PY
)
  set +a
fi

URL="${CURSOR_AUTOMATION_WEBHOOK_URL:-}"
TOKEN="${CURSOR_AUTOMATION_WEBHOOK_TOKEN:-}"
if [[ -z "$URL" || -z "$TOKEN" ]]; then
  echo "ERROR: задайте CURSOR_AUTOMATION_WEBHOOK_URL и CURSOR_AUTOMATION_WEBHOOK_TOKEN в .env"
  echo "Или в Cursor Dashboard: Automation → Run now, инструкция из .cursor/automation-instructions.txt"
  exit 1
fi

CONTEXT="${1:-Ручной запуск после push в main. Полный выпуск по agents/fn-director.md без текста рекламы (как утро).}"

BODY="$(CTX="$CONTEXT" python3 - <<'PY'
import json, os
print(json.dumps({"source": "manual", "context": os.environ["CTX"]}, ensure_ascii=False))
PY
)"

code="$(curl -sS -o /tmp/cursor-webhook-response.txt -w "%{http_code}" \
  -X POST "$URL" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "$BODY")"

if [[ "$code" =~ ^2 ]]; then
  echo "webhook_ok http=$code"
  head -c 500 /tmp/cursor-webhook-response.txt 2>/dev/null || true
  echo
  exit 0
fi

echo "webhook_failed http=$code"
cat /tmp/cursor-webhook-response.txt 2>/dev/null || true
exit 1