#!/usr/bin/env python3
"""Открывает один слот дневной пачки: свой run_dir и уже известное время отложки."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.kie_jobs import preserve_legacy_job, record_replacement  # noqa: E402
from newsagent.runtime import file_lock, publication_allowed, memory_dir, profile_id, iso, load_dotenv, now_msk, parse_iso, read_json, repo_root, write_json  # noqa: E402


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--publish-at", required=True)
    parser.add_argument("--reason", default="regular")
    parser.add_argument("--fresh", action="store_true")
    args = parser.parse_args()
    root = repo_root()
    moment = parse_iso(args.publish_at)
    stamp = moment.strftime("%H%M")
    run_id = f"R-{moment.strftime('%Y%m%d')}-{stamp}-{args.reason[:3]}"
    run_dir = memory_dir(root) / "runs" / run_id
    with file_lock(run_dir / ".critic.lock"), file_lock(run_dir / ".compose.lock"):
        return _open_locked(args, root, moment, run_id, run_dir)


def _open_locked(args, root, moment, run_id, run_dir) -> int:
    result_path = run_dir / "publish-result.json"
    if result_path.exists() and read_json(result_path).get("status") in {"sent", "scheduled", "delivery_unknown", "queued"}:
        print("SLOT_BUSY")
        return 2
    if run_dir.exists() and not args.fresh and (run_dir / "story.json").exists():
        # Повторный prepare той же минуты не стирает уже выбранную новость и её карточку.
        print(f"run_dir={run_dir.relative_to(root)}")
        print(f"publish_at={iso(moment)} reason={args.reason}")
        print("reused=1")
        return 0
    if run_dir.exists():
        # Замена сюжета: design.json, critic.json и фото прошлого сюжета не должны попасть в новую попытку.
        preserve_legacy_job(run_dir)
        if args.fresh and (run_dir / "kie-job.json").is_file():
            record_replacement(run_dir)
        for path in run_dir.iterdir():
            if path.name in {".compose.lock", ".kie.lock", ".critic.lock"}:
                continue
            if args.fresh and path.name in {"difficulties", "ai-usage.json"}:
                continue  # отчёты и расходы всех замен за эту минуту
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
    run_dir.mkdir(parents=True, exist_ok=True)
    now = now_msk()
    context = {
        "run_id": run_id,
        "profile": profile_id(),
        "started_at": iso(now),
        "timezone": "Europe/Moscow",
        "publish_allow": publication_allowed(),
        "publish_backend": os.environ.get("PUBLISH_BACKEND", "bot").strip() or "bot",
        "run_dir": str(run_dir.relative_to(root)),
    }
    write_json(run_dir / "context.json", context)
    write_json(
        run_dir / "slot-plan.json",
        {
            "status": "ok",
            "publish_at": iso(moment),
            "reason": args.reason,
            "prepare": True,
            "seconds_until": int((moment - now).total_seconds()),
            "in_blackout_now": False,
            "batch_defer": True,
            "now": iso(now),
        },
    )
    ads_path = memory_dir(root) / "day-ads.json"
    if ads_path.exists():
        write_json(run_dir / "ads.json", read_json(ads_path))
    else:
        write_json(run_dir / "ads.json", {"status": "ok", "slots": [], "items": []})
    batch_path = memory_dir(root) / "batch-urls.json"
    urls = []
    if batch_path.exists():
        payload = read_json(batch_path)
        if payload.get("date") == now.date().isoformat():
            urls = payload.get("urls") or []
    write_json(run_dir / "exclude.json", {"urls": urls})
    print(f"run_dir={context['run_dir']}")
    print(f"publish_at={iso(moment)} reason={args.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
