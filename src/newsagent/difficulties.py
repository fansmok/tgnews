from __future__ import annotations

import hashlib
import re
from datetime import timedelta
from pathlib import Path

from newsagent.runtime import memory_dir, append_incident, file_lock, now_msk, read_json, repo_root, write_json

EXPECTED = "expected"
ESCALATE_DAYS = 3
ESCALATE_WINDOW = 7

SECRET_MARKERS = re.compile(
    r"(\b\d{6,12}:[A-Za-z0-9_-]{20,}\b|"
    r"(?:telegram[_-]?bot[_-]?token|gemini[_-]?api[_-]?key|kie[_-]?api[_-]?key|"
    r"qstash[_-]?token|cursor[_-]?automation[_-]?webhook[_-]?(?:token|url)|"
    r"api[_-]?hash|string[_-]?session|login[_-]?session|phone[_-]?code[_-]?hash)"
    r"""["']?\s*[:=]\s*\S+|Bearer\s+\S+|https?://[^/\s]+:[^/\s]+@|AIza[0-9A-Za-z_-]{30,})""",
    re.IGNORECASE,
)


class SecretInReport(RuntimeError):
    pass


def assert_no_secrets(*parts: str) -> None:
    for part in parts:
        if part and SECRET_MARKERS.search(part):
            raise SecretInReport("в отчёте о трудности нельзя записывать секреты")


def report_difficulty(
    run_dir: Path,
    *,
    role: str,
    run_id: str,
    status: str,
    severity: str = "low",
    category: str = "other",
    summary: str = "",
    recovered: str = "",
    fix: str = "",
    files: list[str] | None = None,
    queue_path: Path | None = None,
    kind: str = "",
) -> dict:
    """category=expected — штатная ситуация (нет новости, дубль, REWORK, внешний API).
    В очередь инцидентов она не идёт и фиксера не будит, пока не повторится несколько дней подряд."""
    if status not in {"none", "difficulty"}:
        raise ValueError("status must be none or difficulty")
    files = files or []
    assert_no_secrets(role, run_id, severity, category, kind, summary, recovered, fix, " ".join(files))
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", role):
        raise ValueError("invalid role")
    folder = run_dir / "difficulties"
    path = folder / f"{role}.json"
    payload = {
        "role": role,
        "day": now_msk().date().isoformat(),
        "run_id": run_id,
        "status": status,
        "severity": severity,
        "category": category,
        "kind": kind or role,
        "summary": summary.strip(),
        "recovered": recovered.strip(),
        "fix": fix.strip(),
        "files": files,
        "incident_id": "",
    }
    with file_lock(folder / ".reports.lock"):
        if path.exists():
            previous = read_json(path)
            if previous.get("status") == "difficulty":
                if status == "none":
                    return previous
                if all(previous.get(k) == payload[k] for k in ("day", "category", "severity", "kind", "summary")):
                    return previous
                # Новое событие не должно затереть открытый инцидент той же роли.
                key = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
                archive = folder / f"{role}-{key}.json"
                write_json(archive, previous)
        if status == "difficulty":
            for old in folder.glob(f"{role}-*.json"):
                item = read_json(old)
                if all(item.get(k) == payload[k] for k in ("role", "day", "category", "severity", "kind", "summary")):
                    return item
        if status == "difficulty" and category != EXPECTED:
            payload["incident_id"] = append_incident(
                role=role,
                run_id=run_id,
                severity=severity,
                category=category,
                what=payload["summary"] or "трудность без описания",
                recovered=payload["recovered"] or "не указано",
                fix=payload["fix"] or "разобрать фиксеру",
                files=files or ["none"],
                queue_path=queue_path,
            )
        write_json(path, payload)
    return payload


def _escalate_recurring(expected: list[dict], noise_path: Path | None, queue_path: Path | None) -> list[dict]:
    """Штатная ситуация, повторившаяся ESCALATE_DAYS разных дней за неделю, — уже повод для фиксера."""
    if not expected:
        return []
    path = noise_path or (memory_dir(repo_root()) / "expected-noise.json")
    noise = read_json(path) if path.exists() else {}
    today = now_msk().date()
    oldest = (today - timedelta(days=ESCALATE_WINDOW - 1)).isoformat()
    escalated = []
    escalations = noise.setdefault("_last_escalation", {})
    for item in expected:
        kind = item.get("kind") or item.get("role") or "unknown"
        day = item.get("day") or today.isoformat()
        if day < oldest or day <= escalations.get(kind, ""):
            continue
        entry = noise.get(kind) or {"days": [], "samples": []}
        if day in entry["days"]:
            continue
        days = sorted({d for d in entry["days"] if d >= oldest} | {day})
        samples = list(dict.fromkeys(entry["samples"] + [(item.get("summary") or "")[:180]]))[-3:]
        if len(days) < ESCALATE_DAYS:
            noise[kind] = {"days": days, "samples": samples}
            continue
        noise.pop(kind, None)
        escalations[kind] = max(days)
        what = f"штатная ситуация «{kind}» повторилась {len(days)} дня за неделю; примеры: " + " | ".join(
            sample for sample in samples if sample
        )
        escalated.append(
            {
                **item,
                "category": "recurring",
                "severity": "medium",
                "summary": what,
                "fix": "найти общую причину повторов",
                "incident_id": append_incident(
                    role=item.get("role") or "unknown",
                    run_id=item.get("run_id") or "",
                    severity="medium",
                    category="recurring",
                    what=what,
                    recovered=item.get("recovered") or "выпуск шёл штатно",
                    fix="найти общую причину повторов",
                    files=item.get("files") or ["none"],
                    queue_path=queue_path,
                ),
            }
        )
    write_json(path, noise)
    return escalated


def collect_difficulties(
    run_dir: Path,
    extra_dirs: list[Path] | None = None,
    *,
    noise_path: Path | None = None,
    queue_path: Path | None = None,
) -> dict:
    """Сводка для фиксера. extra_dirs — остальные слоты той же пачки: их трудности тоже в одной сводке."""
    reports = []
    for location in dict.fromkeys([run_dir, *(extra_dirs or [])]):
        folder = location / "difficulties"
        if folder.exists():
            for path in sorted(folder.glob("*.json")):
                reports.append(read_json(path))
    raised = [item for item in reports if item.get("status") == "difficulty"]
    expected = [item for item in raised if item.get("category") == EXPECTED]
    difficulties = [item for item in raised if item.get("category") != EXPECTED]
    path = noise_path or memory_dir(repo_root()) / "expected-noise.json"
    with file_lock(path.with_suffix(".lock")):
        for incident in _escalate_recurring(expected, path, queue_path):
            # До закрытия фиксера повторный finish не должен потерять этот инцидент.
            write_json(run_dir / "difficulties" / f"{incident['incident_id']}.json", incident)
            difficulties.append(incident)
    queue = queue_path or memory_dir(repo_root()) / "pipeline-fix-queue.md"
    if difficulties and queue.exists():
        closed = set(re.findall(r"^## (INC-[^\n]+)\nstatus: (?:fixed|needs-human)\s*$",
                                queue.read_text(encoding="utf-8"), flags=re.M))
        difficulties = [d for d in difficulties if d.get("incident_id") not in closed]
    difficulties = list({d.get("incident_id") or (d["run_id"], d["role"]): d for d in difficulties}.values())
    clean = sorted({item["role"] for item in reports if item.get("status") == "none"})
    lines = ["# Сводка трудностей для фиксера", ""]
    if not reports:
        lines.append("Роли не сдали ни одного отчёта.")
    elif not difficulties:
        lines.append("Трудностей нет. Роли: " + ", ".join(clean) + ".")
    else:
        lines.append(f"Трудностей: {len(difficulties)}.")
        for item in difficulties:
            lines.extend(
                [
                    "",
                    f"## {item.get('incident_id') or item.get('role')}",
                    f"- роль: {item.get('role')}, прогон: {item.get('run_id')}",
                    f"- тяжесть: {item.get('severity')}",
                    f"- что случилось: {item.get('summary')}",
                    f"- как обошлись в этом выпуске: {item.get('recovered')}",
                    f"- что поправить насовсем: {item.get('fix')}",
                    "- файлы: " + (", ".join(f"`{name}`" for name in item.get("files") or []) or "не указаны"),
                ]
            )
    brief = "\n".join(lines) + "\n"
    (run_dir / "fixer-brief.md").write_text(brief, encoding="utf-8")
    payload = {
        "reports": len(reports),
        "difficulties": len(difficulties),
        "clean_roles": clean,
        "expected": sorted({item.get("kind") or item.get("role") for item in expected}),
        "incidents": [item.get("incident_id") for item in difficulties if item.get("incident_id")],
    }
    write_json(run_dir / "fixer-brief.json", payload)
    return payload
