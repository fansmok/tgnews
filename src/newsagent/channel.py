"""Настройки одного канала. Код читает shared/channel.json, а не зашитые пути и цвета."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from newsagent.profiles import apply, automatic_grid, source_rows, validate_voice
from newsagent.runtime import channel_env, profile_id, read_json, repo_root

_CACHE: dict | None = None


def load() -> dict:
    global _CACHE
    if _CACHE is None:
        root = repo_root()
        base = read_json(root / "shared" / "channel.json")
        name = profile_id()
        if name == "football":
            validate_voice(base.get("voice", {}))
            _CACHE = base
        else:
            path = root / "profiles" / f"{name}.json"
            if not path.is_file():
                raise ValueError(f"Нет профиля {path.relative_to(root)}")
            _CACHE = apply(base, read_json(path), name, root)
    return _CACHE


def file(key: str) -> Path:
    return repo_root() / load()["files"][key]


def sources() -> dict:
    conf = read_json(file("sources"))
    profile = load()
    if "sources" in profile:
        conf.update(telegram_channels=source_rows(profile["sources"]), rss_enabled=False, feeds=[])
    else:
        from newsagent.telegram_ids import source_handle
        for row in conf["telegram_channels"]:
            row["handle"] = source_handle(row["handle"])
    extra = channel_env("TGNEWS_EXTRA_SOURCES")
    if extra:
        # Добавить источники в готовую Automation можно без изменения репозитория.
        old = conf["telegram_channels"]
        rows = source_rows([s.strip() for s in extra.replace("\n", ",").split(",") if s.strip()])
        known = {v["handle"] for v in old}
        if any(r["handle"] in known for r in rows):
            raise ValueError("Источник из TGNEWS_EXTRA_SOURCES уже есть в профиле")
        conf["telegram_channels"] = [*old, *rows]
    if "hours" in profile:
        conf["max_age_hours"], conf["expand_age_hours"], conf["deeper_age_hours"] = profile["hours"]
    return conf


def brand() -> dict:
    conf = read_json(file("brand"))
    for field, target in (("primary", "green"), ("panel", "panel"), ("accent", "yellow")):
        if field in visual():
            conf["colors"][target] = visual()[field]
    return conf


def voice() -> dict:
    return load().get("voice", {})


def valid_author_comment(comment: str) -> bool:
    label = voice().get("label", "Мнение автора")
    return (len(comment) <= 160 and "\n" not in comment
            and not comment.casefold().startswith(label.casefold())
            and not any(ord(c) >= 0x1F000 or 0x2600 <= ord(c) <= 0x27BF for c in comment))


def football() -> bool:
    return load().get("football", True)


def profile_version() -> str:
    if profile_id() == "football":
        return ""
    raw = json.dumps(load(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def direction() -> str:
    """Короткая памятка общая для рейтинга, копирайтера и критика."""
    cfg = load()
    if profile_id() == "football":
        return ""
    return f'Спорт — {cfg["sport"]}. Тема — {topic()}. {cfg.get("editorial", "")}'.strip()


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
    path = visual()["reference"] if style == "stadium" else visual()["references"][style]["file"]
    if path == "auto":
        from newsagent.palette_reference import materialize
        return materialize(repo_root() / "tmp" / "profile-references" / profile_id(), brand()["colors"], style)
    return repo_root() / path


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
            if (profile_id() != "football" or visual().get("references")) and (image.width != image.height or image.width < 1024):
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
    config = load().get("grid") or {}
    return automatic_grid(config) if "start" in config or "end" in config else config


def palette_phrase() -> str:
    """Палитра для промпта Kie: коды из brand.json, роли — из channel.json."""
    colors = brand()["colors"]
    parts = []
    for key, name in visual().get("color_roles") or []:
        code = colors.get(key)
        if code:
            parts.append(f"{code} ({name})")
    return ", ".join(parts)
