#!/usr/bin/env python3
"""Вердикт fn-critic одной командой: critic.json + отчёт роли."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.checks import board_review_ok, draft_fingerprint, review_fingerprint  # noqa: E402
from newsagent.difficulties import report_difficulty  # noqa: E402
from newsagent.runtime import file_lock, load_dotenv, read_json, repo_root, write_json  # noqa: E402


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--verdict", choices=["APPROVE_TEXT", "PASS", "REWORK", "REJECT"], required=True)
    parser.add_argument("--target", choices=["", "fn-copy", "fn-design"], default="")
    parser.add_argument("--issue", action="append", default=[])
    parser.add_argument("--voice-only", action="store_true")
    parser.add_argument("--review", help="версия из заголовка critic-brief.md")
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    if not run_dir.is_absolute():
        run_dir = repo_root() / run_dir
    with file_lock(run_dir / ".critic.lock"):
        return decide(run_dir, args)


def decide(run_dir: Path, args) -> int:
    machine = read_json(run_dir / "machine.json") if (run_dir / "machine.json").exists() else {}
    draft = machine.get("phase") == "draft"
    if args.verdict == "APPROVE_TEXT" and not draft:
        print("ERROR нужен черновик, проверь текущий бриф")
        return 1
    if draft and (args.verdict == "PASS" or args.target == "fn-design"):
        print("ERROR сначала проверь текст и исходник, затем APPROVE_TEXT")
        return 1
    issues = list(dict.fromkeys(item.strip() for item in args.issue if item.strip()))
    if bool(issues) != (args.verdict in {"REJECT", "REWORK"}):
        print("ERROR PASS без замечаний, REWORK и REJECT требуют --issue")
        return 1
    if ((args.verdict != "REWORK" and args.target) or (args.voice_only and args.target != "fn-copy")):
        print("ERROR --target только для REWORK, --voice-only только для fn-copy")
        return 1
    if args.verdict == "REWORK" and (not args.target or not issues):
        print("ERROR REWORK требует --target и хотя бы один --issue")
        return 1
    target = args.target if args.verdict == "REWORK" else ""
    verdict = {"verdict": args.verdict, "target": target, "issues": issues}
    if args.voice_only:
        verdict["voice_only"] = True
    try:
        version = draft_fingerprint(run_dir) if draft else review_fingerprint(run_dir)
    except (OSError, ValueError, KeyError, TypeError):
        print("ERROR комплект поста неполный")
        return 1
    if (draft or args.review or (run_dir / "critic-brief.md").exists()) and args.review != version[:12]:
        print("ERROR нужна актуальная версия --review из critic-brief.md")
        return 1
    verdict["review_hash"] = version
    if args.verdict in {"APPROVE_TEXT", "PASS"} and machine.get("status") != "PASS":
        print("ERROR нужен machine PASS")
        return 1
    if args.verdict == "PASS" and read_json(run_dir / "design.json").get("board_review") == "critic":
        try:
            verdict["board"] = read_json(run_dir / "critic-board.json")
            correct = board_review_ok(run_dir, verdict)
        except (OSError, ValueError, TypeError, KeyError):
            correct = False
        if not correct:
            print("REFUSE нужна точная расшифровка готовой инфографики в critic-board.json")
            return 1
    if draft:
        verdict["phase"] = "draft"
        if args.verdict == "APPROVE_TEXT":
            if (run_dir / "critic.json").exists():
                print("ERROR у версии уже есть решение")
                return 1
            from pipeline import approve_text

            return approve_text(run_dir, version)
    write_json(run_dir / "critic.json", verdict)
    context = run_dir / "context.json"
    report_difficulty(
        run_dir,
        role="fn-critic",
        run_id=read_json(context)["run_id"] if context.exists() else run_dir.name,
        status="none",
    )
    print(f"{args.verdict} {target} {'; '.join(issues)}".strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
