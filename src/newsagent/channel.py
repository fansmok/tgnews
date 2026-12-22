"""Настройки одного канала. Код читает shared/channel.json, а не зашитые пути и цвета."""

from __future__ import annotations

from pathlib import Path

from newsagent.runtime import read_json, repo_root

_CACHE: dict | None = None


def load() -> dict:
    global _CACHE
    if _CACHE is None:
        _CACHE = read_json(repo_root() / "shared" / "channel.json")
    return _CACHE


def file(key: str) -> Path:
    return repo_root() / load()["files"][key]


def topic() -> str:
    return str(load().get("topic") or "").strip()


def prompt_rules(document: str) -> str:
    """Примеры оформления остаются в памятке. Стиль без разметки передаём целиком."""
    _, start, rest = document.partition("<!-- prompt -->")
    rules, end, _ = rest.partition("<!-- /prompt -->")
    return rules.strip() if start and end and rules.strip() else document.strip()


def visual() -> dict:
    return load()["visual"]


def reference_image() -> Path:
    return repo_root() / visual()["reference"]


def footer() -> str:
    return str(visual()["footer"])


def moment_hours() -> float:
    return float(load().get("gates", {}).get("moment_hours", 0.5))


def grid() -> dict:
    return load().get("grid") or {}


def palette_phrase() -> str:
    """Палитра для промпта Kie: коды из brand.json, роли — из channel.json."""
    colors = read_json(file("brand"))["colors"]
    parts = []
    for key, name in visual().get("color_roles") or []:
        code = colors.get(key)
        if code:
            parts.append(f"{code} ({name})")
    return ", ".join(parts)
