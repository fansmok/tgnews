from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from typing import Any

import httpx

from newsagent.runtime import memory_dir, repo_root, write_json
from newsagent.usage import record_request

ROOT = "https://generativelanguage.googleapis.com/v1beta"
PREFERRED = (
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3-flash",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
)


DOWN_TTL = 15 * 60


class GeminiUnavailable(RuntimeError):
    pass


def _down_path():
    return memory_dir(repo_root()) / "gemini-down.json"


def _check_down() -> None:
    path = _down_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        until = float(data.get("at") or 0) + DOWN_TTL
    except (OSError, ValueError, TypeError, AttributeError):
        return
    if time.time() < until:
        raise GeminiUnavailable(f"cached: {data.get('reason')}")


def _mark_down(reason: str) -> GeminiUnavailable:
    """Гео-блок или неверный ключ не лечатся другой моделью: остальные этапы выпуска не тратят запросы."""
    try:
        write_json(_down_path(), {"at": time.time(), "reason": reason})
    except OSError:
        pass
    return GeminiUnavailable(reason)


def _cooldown_path(model: str):
    key = hashlib.sha256(model.encode()).hexdigest()[:16]
    return _down_path().with_name(f"gemini-wait-{key}.json")


def _cooling(model: str) -> bool:
    try:
        return float(json.loads(_cooldown_path(model).read_text(encoding="utf-8"))["until"]) > time.time()
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _backoff(model: str, response: httpx.Response) -> None:
    """404 обходится сразу, 429 не повторяем до Retry-After (с ограничением)."""
    try:
        seconds = int(getattr(response, "headers", {}).get("Retry-After", "60"))
    except (TypeError, ValueError):
        seconds = 60
    ttl = DOWN_TTL if response.status_code == 404 else max(5, min(seconds, DOWN_TTL))
    try:
        write_json(_cooldown_path(model), {"until": time.time() + ttl})
    except OSError:
        pass


def _fatal_400(response: httpx.Response) -> bool:
    text = response.text[:2000].lower()
    return "location is not supported" in text or "api key not valid" in text or "failed_precondition" in text


def _key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise GeminiUnavailable("GEMINI_API_KEY is empty")
    return key


def _headers() -> dict[str, str]:
    return {"x-goog-api-key": _key(), "Content-Type": "application/json"}


def list_flash_models() -> list[str]:
    response = httpx.get(f"{ROOT}/models", headers=_headers(), timeout=20)
    if response.status_code in (401, 403):
        raise GeminiUnavailable(f"auth {response.status_code}")
    if response.status_code >= 400:
        raise GeminiUnavailable(f"models {response.status_code}")
    names: list[str] = []
    for item in response.json().get("models") or []:
        methods = item.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        name = str(item.get("name") or "").removeprefix("models/")
        if not name or any(skip in name for skip in ("image", "tts", "embedding", "live")):
            continue
        names.append(name)
    flash = [name for name in names if "flash" in name]
    return flash or names


def model_order() -> list[str]:
    chosen = os.environ.get("GEMINI_MODEL", "").strip()
    ordered: list[str] = []
    for name in ((chosen,) if chosen else ()) + PREFERRED:
        if name and name not in ordered:
            ordered.append(name)
    return ordered


def _candidate_text(payload: dict[str, Any]) -> str:
    candidates = payload.get("candidates") or []
    if not candidates:
        raise GeminiUnavailable("empty candidates")
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    texts = [str(part.get("text") or "") for part in parts if part.get("text")]
    if not texts:
        raise GeminiUnavailable("empty text")
    return "\n".join(texts)


def image_part(payload: bytes, mime: str = "image/jpeg") -> dict[str, Any]:
    return {"inline_data": {"mime_type": mime, "data": base64.b64encode(payload).decode("ascii")}}


def _matches(value: Any, schema: dict) -> bool:
    """Не отдавать этапам оборванный ответ, null или строки вместо массивов."""
    kind = schema.get("type")
    if kind == "OBJECT":
        props = schema.get("properties", {})
        return (isinstance(value, dict) and all(k in value for k in schema.get("required", []))
                and all(_matches(value[k], props[k]) for k in props if k in value))
    if kind == "ARRAY":
        return isinstance(value, list) and all(_matches(v, schema.get("items", {})) for v in value)
    if kind == "STRING":
        return isinstance(value, str) and ("enum" not in schema or value in schema["enum"])
    if kind == "BOOLEAN":
        return isinstance(value, bool)
    if kind in {"NUMBER", "INTEGER"}:
        return type(value) is int or (kind == "NUMBER" and type(value) is float)
    return True


def generate_json(
    prompt: str,
    schema: dict[str, Any],
    *,
    temperature: float,
    images: list[dict[str, Any]] | None = None,
    max_output: int | None = None,
) -> tuple[dict[str, Any], str]:
    body = {
        "contents": [{"parts": [*(images or []), {"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    _key()
    _check_down()
    models = model_order()
    last = "models cooling down"
    tried = 0
    attempts = 0
    # Сверка инфографики после Kie не должна сдаваться после двух моделей с квотой одной версии.
    model_cap = len(models) if images else 2
    for model in models:
        if _cooling(model):
            continue
        if tried >= model_cap or attempts >= 3:
            break
        tried += 1
        config = body["generationConfig"]
        if max_output and not images:
            # 2.5 Flash поддерживает отключение thinking. Для прочих моделей
            # оставляем запас на внутренние токены. Таблицы никогда не режем.
            if model in {"gemini-2.5-flash", "gemini-2.5-flash-lite"}:
                config["thinkingConfig"] = {"thinkingBudget": 0}
                config["maxOutputTokens"] = max_output
            else:
                config.pop("thinkingConfig", None)
                config["maxOutputTokens"] = max_output + 2048
        for attempt in range(2):
            if attempts >= 3:
                break
            attempts += 1
            try:
                response = httpx.post(
                    f"{ROOT}/models/{model}:generateContent",
                    headers=_headers(),
                    json=body,
                    timeout=90 if images else 45,
                )
            except httpx.HTTPError as exc:
                record_request(None)
                last = type(exc).__name__
                time.sleep(0.4 * (attempt + 1))
                continue
            if response.status_code >= 400:
                record_request(None)
            if response.status_code in (402, 404, 429):
                _backoff(model, response)
                last = f"{model} {response.status_code}"
                if response.status_code in (402, 404):
                    tried -= 1
                    attempts -= 1
                break
            if response.status_code in (408, 500, 502, 503, 504):
                last = f"{model} {response.status_code}"
                time.sleep(0.4 * (attempt + 1))
                continue
            if response.status_code in (401, 403):
                raise _mark_down(f"auth {response.status_code}")
            if response.status_code == 400 and _fatal_400(response):
                raise _mark_down(f"{model} 400 location/key")
            if response.status_code >= 400:
                last = f"{model} {response.status_code}"
                break
            try:
                raw = response.json()
            except ValueError:
                record_request(None)
                last = f"{model} invalid JSON"
                continue
            record_request(raw)
            try:
                data = json.loads(_candidate_text(raw))
            except (ValueError, AttributeError, IndexError, KeyError, TypeError, GeminiUnavailable):
                last = f"{model} invalid or empty response"
                continue
            if not isinstance(data, dict) or not _matches(data, schema):
                last = f"{model} invalid schema"
                continue
            return data, model
    raise GeminiUnavailable(last)
