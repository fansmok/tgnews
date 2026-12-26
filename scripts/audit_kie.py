#!/usr/bin/env python3
"""Локальная сверка квитанций последней генерации без доступа к Kie и Telegram."""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.kie_claims import check_ledger  # noqa: E402
from newsagent.kie_jobs import story_keys, task_summary, task_ref  # noqa: E402
from newsagent.runtime import load_dotenv, memory_dir, profile_id, read_json, repo_root  # noqa: E402


def audit(memory: Path) -> dict:
    groups = defaultdict(lambda: {"ids": set(), "latest": 0.0, "creating": False})
    unreadable = 0
    receipts = list((memory / "kie-jobs").glob("*.json"))
    receipts.extend((memory / "kie-jobs/slots").glob("*.json"))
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


def find_task(memory: Path, task_id: str) -> list[dict]:
    """Поиск по точному ID в квитанциях минут, в том числе после удаления папки выпуска."""
    rows = []
    for slot in sorted((memory / "kie-jobs/slots").glob("*.json")):
        try:
            job = read_json(slot)
        except (OSError, ValueError):
            continue
        if not task_id or not isinstance(job, dict) or job.get("task_id") != task_id:
            continue
        row = {"slot_msk": slot.stem, **task_summary(job)}
        history = memory / "kie-jobs/history" / slot.name
        if history.is_file():
            try:
                row["replaced"] = read_json(history)
            except (OSError, ValueError):
                row["history_error"] = True
        rows.append(row)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id", help="ID из кабинета Kie для поиска по минутам этого профиля")
    parser.add_argument("--ledger", nargs="?", const="", metavar="YYYYMMDD-HHMM",
                        help="сверить общий журнал Git, при необходимости указать минуту МСК")
    args = parser.parse_args()
    load_dotenv()
    memory = memory_dir(repo_root())
    if args.ledger is not None:
        if args.ledger:
            try:
                if datetime.strptime(args.ledger, "%Y%m%d-%H%M").strftime("%Y%m%d-%H%M") != args.ledger:
                    raise ValueError
            except ValueError:
                parser.error("укажите минуту МСК в формате YYYYMMDD-HHMM")
        info = check_ledger(repo_root(), profile_id(), args.ledger)
        print(json.dumps(info, ensure_ascii=False))
        return 0 if info["ledger"] == "readable" else 2
    if args.task_id is not None:
        if not args.task_id.strip():
            parser.error("пустой ID")
        print("task_ref=" + task_ref(args.task_id.strip()))
        rows = find_task(memory, args.task_id.strip())
        if not rows:
            print("Нет совпадения в локальных квитанциях минут. Это не исключает списания.")
            return 2
        print(json.dumps(rows, ensure_ascii=False))
        return 0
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
