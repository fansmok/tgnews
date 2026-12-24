#!/usr/bin/env python3
"""Локальная сверка квитанций последней генерации без доступа к Kie и Telegram."""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.kie_jobs import story_keys  # noqa: E402
from newsagent.runtime import load_dotenv, memory_dir, read_json, repo_root  # noqa: E402


def audit(memory: Path) -> dict:
    groups = defaultdict(lambda: {"ids": set(), "latest": 0.0, "creating": False})
    unreadable = 0
    receipts = list((memory / "kie-jobs").glob("*.json"))
    for run in (memory / "runs").glob("*/story.json"):
        receipt = run.with_name("kie-job.json")
        receipts.append(receipt if receipt.is_file() else run.with_name("design.json"))
    for path in receipts:
        if not path.is_file():
            continue
        try:
            job = read_json(path)
            if path.name == "design.json" and not job.get("task_id"):
                continue
            key = job.get("story_key")
            if not key:
                story = read_json(path.with_name("story.json"))
                key = story_keys(story, job.get("source_hash") or "")[0]
            row = groups[key]
            row["latest"] = max(row["latest"], path.stat().st_mtime)
            if job.get("task_id"):
                row["ids"].add(job["task_id"])
            elif job.get("status") == "creating":
                row["creating"] = True
            else:
                unreadable += 1
        except (OSError, AttributeError, TypeError, ValueError):
            unreadable += 1
    result = {"stories": len(groups), "duplicates": sum(len(x["ids"]) > 1 for x in groups.values()),
              "unreadable": unreadable}
    if groups:
        latest = max(groups.values(), key=lambda item: item["latest"])
        result.update(latest_tasks=len(latest["ids"]), latest_unconfirmed=int(latest["creating"] and not latest["ids"]))
    return result


def main() -> int:
    load_dotenv()
    memory = memory_dir(repo_root())
    result = audit(memory)
    print(" ".join(f"{k}={v}" for k, v in result.items()))
    history = memory / "kie-jobs" / "history"
    for path in sorted(history.glob("*.json"), reverse=True)[:10]:
        try:
            print(path.stem, json.dumps(read_json(path), ensure_ascii=False))
        except (OSError, ValueError):
            print(path.stem, "не удалось прочитать причины замен")
            result["unreadable"] += 1
    if not result["stories"]:
        print("Нет локальных квитанций Kie. Проверить число генераций по этим данным нельзя.")
        return 2
    return int(bool(result["duplicates"] or result["unreadable"] or result["latest_unconfirmed"]))


if __name__ == "__main__":
    raise SystemExit(main())
