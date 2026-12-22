"""Агрегаты ответов Gemini. Тексты, картинки, адреса и ключи в отчёт не попадают."""
from __future__ import annotations

import os
from pathlib import Path

from newsagent.runtime import file_lock, read_json, write_json

FIELDS = ("promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount", "cachedContentTokenCount", "totalTokenCount")


def record_request(response: dict | None) -> None:
    folder, role = os.getenv("TGNEWS_USAGE_DIR"), os.getenv("TGNEWS_USAGE_ROLE")
    if not folder or not role:
        return
    path = Path(folder) / "ai-usage.json"
    try:
        with file_lock(path.with_suffix(".lock")):
            usage = read_json(path) if path.exists() else {}
            row = usage.setdefault(role, {})
            row["requests"] = row.get("requests", 0) + 1
            meta = response.get("usageMetadata") if isinstance(response, dict) else None
            if not isinstance(meta, dict) or type(meta.get("totalTokenCount")) is not int:
                row["unmetered"] = row.get("unmetered", 0) + 1
            if isinstance(meta, dict):
                for key in FIELDS:
                    if type(meta.get(key)) is int:
                        row[key] = row.get(key, 0) + meta[key]
            write_json(path, usage)
    except (OSError, ValueError, TypeError, AttributeError):
        # Сбой необязательной статистики не повод повторять оплаченный запрос.
        return


def summarize(runs: Path) -> dict:
    """Суммируем сохранённые счётчики, не читая содержимое постов."""
    totals = {"runs": 0, "requests": 0, "unmetered": 0, "totalTokenCount": 0, "by_stage": {}, "unreadable": 0}
    for path in runs.glob("R-*/ai-usage.json"):
        try:
            rows = read_json(path)
            if not isinstance(rows, dict) or not all(isinstance(row, dict) for row in rows.values()):
                raise ValueError("invalid usage")
        except (ValueError, OSError):
            totals["unreadable"] += 1
            continue
        totals["runs"] += 1
        for role, counters in rows.items():
            dest = totals["by_stage"].setdefault(role, {})
            for key in ("requests", "unmetered", *FIELDS):
                if type(counters.get(key)) is int:
                    dest[key] = dest.get(key, 0) + counters[key]
                    if key in {"requests", "unmetered", "totalTokenCount"}:
                        totals[key] += counters[key]
    return totals
