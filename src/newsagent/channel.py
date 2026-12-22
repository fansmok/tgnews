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


def reference_image(style: str = "stadium") -> Path:
    if style == "stadium":
        return repo_root() / visual()["reference"]
    return repo_root() / visual()["references"][style]["file"]


def reference_look(style: str) -> str:
    if style == "stadium":
        return visual()["look"]
    return visual()["references"][style]["look"]


def check_reference(style: str) -> Path:
    """Проверяем читаемость до отправки. Старые каналы могут использовать один образец."""
    from PIL import Image

    path = reference_image(style)
    look = reference_look(style)
    if not isinstance(look, str) or not look.strip():
        raise ValueError("пустое описание света")
    try:
        with Image.open(path) as image:
            if visual().get("references") and (image.width != image.height or image.width < 1024):
                raise ValueError("нужен квадрат от 1024 пикселей")
            image.load()
    except Image.DecompressionBombError as exc:
        raise ValueError("превышен размер референса") from exc
    return path


def resolve_reference(preferred: str) -> tuple[str, Path]:
    """Дополнительный стиль необязателен. При сбое берём основной файл и его описание вместе."""
    if preferred != "stadium" and preferred in visual().get("references", {}):
        try:
            return preferred, check_reference(preferred)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return "stadium", check_reference("stadium")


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
