#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.usage import summarize  # noqa: E402
from newsagent.runtime import load_dotenv, read_json, repo_root, write_json  # noqa: E402


def analyze_run_efficiency(run_dir: Path) -> dict:
    """Анализирует эффективность прогона: размеры артефактов, задержки, трудности."""
    report = {
        "run_id": run_dir.name,
        "token_waste_detected": [],
        "optimizations_applied": [],
        "recommendations": [],
    }

    usage = run_dir / "ai-usage.json"
    if usage.exists():
        report["gemini"] = read_json(usage)

    # 1. Проверка размера handoff
    handoff_path = repo_root() / ".cursor" / "football-news-handoff.md"
    if handoff_path.exists():
        lines = len(handoff_path.read_text(encoding="utf-8").splitlines())
        if lines > 150:
            report["token_waste_detected"].append(f"handoff too long ({lines} lines)")
            report["recommendations"].append("сжать handoff: удалять логи завершённых прошлых ролей")

    # 2. Проверка трудностей
    difficulties_dir = run_dir / "difficulties"
    if difficulties_dir.exists():
        for diff_file in difficulties_dir.glob("*.json"):
            data = read_json(diff_file)
            if data.get("status") == "difficulty" and data.get("category") != "expected":
                role = data.get("role", diff_file.stem)
                report["token_waste_detected"].append(f"retry/difficulty in role {role}")

    # 3. Проверка артефактов дизайна и копирайта
    copy_path = run_dir / "copy.json"
    if copy_path.exists():
        copy_data = read_json(copy_path)
        if copy_data.get("engine") == "cursor":
            report["token_waste_detected"].append("Gemini was unavailable, cursor fallback used extra LLM tokens")

    design_path = run_dir / "design.json"
    if design_path.exists():
        design_data = read_json(design_path)
        if design_data.get("flux_error"):
            report["token_waste_detected"].append("Kie retry/fallback occurred")

    return report


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--run-dir")
    group.add_argument("--usage", action="store_true", help="суммарный расход Gemini по сохранённым прогонам")
    args = parser.parse_args()
    if args.usage:
        print(json.dumps(summarize(repo_root() / "memory" / "runs"), ensure_ascii=False, indent=2))
        return 0

    run_dir = Path(args.run_dir)
    if not run_dir.is_absolute():
        run_dir = repo_root() / run_dir

    analysis = analyze_run_efficiency(run_dir)
    write_json(run_dir / "optimization-audit.json", analysis)

    # Подробная диагностика остаётся в закрытой папке. В общие заметки
    # фиксер выносит только конкретные предложения, без текста ошибок API.
    print(f"audit: {len(analysis['token_waste_detected'])} waste items, {len(analysis['recommendations'])} recommendations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
