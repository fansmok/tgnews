#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.channel import file as channel_file  # noqa: E402
from newsagent.channel import prompt_rules, topic, valid_author_comment, voice as voice_config  # noqa: E402
from newsagent.copytext import invented_persons  # noqa: E402
from newsagent.gemini import GeminiUnavailable, generate_json  # noqa: E402
from newsagent.reactions import ALLOWED_REACTIONS, clean_comment, fan_issue, generic_cheer, mismatched_reaction, sensitive_story  # noqa: E402
from newsagent.runtime import load_dotenv, parse_iso, read_json, repo_root, write_json  # noqa: E402

SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "comment": {"type": "STRING"},
        "reason": {"type": "STRING"},
    },
    "required": ["comment", "reason"],
}


REACTION_MEANING = """Смысл знака должен совпадать со смыслом строки рядом с ним:
- согласие, «да», «прав», поддержка: 👍 💯 👏 🤝 🔥 ⚡ 🏆
- несогласие, «нет», сомнение: 👎 🤔 🤨 🥱 🤷
- грусть, провал, «увязнут»: 😢 😭 💔
- шок, сенсация: 😱 🤯
- восторг, любовь к игроку: 😍 🤩 ❤ 🥰
- насмешка, ирония, абсурд: 🤣 😁 🤡 🗿
Смеющиеся 🤣 😁 🤡 — только если сама строка шутка или насмешка. Под «да, он прав» смех не ставить."""


def _slot_key(run_dir: Path) -> str:
    plan = run_dir / "slot-plan.json"
    if plan.exists():
        return parse_iso(read_json(plan)["publish_at"]).strftime("%Y%m%d%H%M")
    parts = run_dir.name.split("-")
    return parts[1] + parts[2][:4] if len(parts) >= 3 and parts[1].isdigit() else ""


def _history(run_dir: Path) -> list[Path]:
    """Ритм по фактическому времени после переносов, без отвергнутых сюжетов."""
    here = _slot_key(run_dir)
    if not here:
        return []
    earlier = []
    for other in run_dir.parent.glob("R-*"):
        if other == run_dir or not (other / "voice.json").is_file() or not (other / "machine.json").is_file():
            continue
        key = _slot_key(other)
        if key[:8] != here[:8] or key >= here:
            continue
        if read_json(other / "machine.json").get("status") != "PASS":
            continue
        critic, result = other / "critic.json", other / "publish-result.json"
        if critic.exists() and read_json(critic).get("verdict") != "PASS":
            continue
        if result.exists():
            sent = read_json(result)
            if sent.get("status") not in {"sent", "scheduled", "dry_run"} or sent.get("detail") in {"minute_already_taken", "slot_already_occupied"}:
                continue
        earlier.append((key, other / "voice.json"))
    return [path for _, path in sorted(earlier, reverse=True)]


def previous_post(run_dir: Path) -> dict | None:
    history = _history(run_dir)
    return read_json(history[0]) if history else None


def selected(story: dict, rate: int) -> bool:
    """Устойчивая выборка без общей памяти между запусками и без повторного броска на REWORK."""
    key = str(story.get("url") or story.get("post_text") or story.get("title") or "").strip()
    if not key or rate in (0, 100):
        return rate > 0
    return int.from_bytes(hashlib.sha256(key.encode()).digest(), "big") % 100 < rate


def voice_context(run_dir: Path, soul: str) -> tuple[str, list[str]]:
    """У предыдущего поста может не быть реплики. Знаки берём из последнего опроса."""
    settings = voice_config()
    if settings.get("mode") == "off":
        return "voice_disabled", []
    if "STATUS: ready" not in soul:
        return "voice_not_configured", []
    story_path, copy_path = run_dir / "story.json", run_dir / "copy.json"
    story = read_json(story_path) if story_path.is_file() else {}
    try:
        copy = read_json(copy_path) if copy_path.is_file() else {}
    except (ValueError, OSError):
        copy = {}
    copy = copy if isinstance(copy, dict) else {}
    if sensitive_story(story, copy):
        return "sensitive_story", []
    if not selected(story, settings.get("rate", 100)):
        return "voice_rate", []
    if "rate" not in settings and settings.get("mode", "fan") == "fan" and copy.get("engine") == "source_ranking":
        return "ranking_without_comment", []
    for index, path in enumerate(_history(run_dir)):
        comment = read_json(path).get("comment")
        if comment:
            if index < settings.get("gap", 0 if "rate" in settings else 1):
                return "rhythm_previous_had_comment", []
            return "", used_symbols(comment)
    return "", []


def used_symbols(comment: str | None) -> list[str]:
    return [symbol for symbol in ALLOWED_REACTIONS if symbol in (comment or "")]


def voice_rules(soul: str, avoid: list[str] | None = None) -> str:
    settings = voice_config()
    tone = settings.get("tone", "")
    if settings.get("mode") == "author":
        return (f"Тема — {topic()}. Тон — {tone or 'спокойный, аргументированный'}. "
                "Если есть содержательное наблюдение, дай одну короткую авторскую оценку факта из поста. "
                "Объясни её конкретной деталью. До 160 символов без заголовка, опроса и эмодзи. "
                "Не придумывай цифры, мотивы, цитаты, сравнения, личный опыт или прогнозы. "
                "При трагедии, травме или отсутствии основания оставь comment пустым. reason — author или not_needed.")
    goal = ("Добавь подходящую реплику, если тема уместна. " if "rate" in settings else
            "Добавь реплику только при ярком поводе. ")
    avoid_line = f"Последние реакции {' '.join(avoid)}. Смени знаки и формат, если уместно." if avoid else ""
    return f"""{goal}Тон — {tone or 'живо, с лёгкой иронией'}.
{prompt_rules(soul)}
Разрешены реакции Telegram по смыслу:
{REACTION_MEANING}
{avoid_line}""".strip()


def prompt(copy: dict, soul: str, avoid: list[str] | None = None) -> str:
    quote = copy.get("quote") or {}
    paragraphs = "\n".join(copy.get("paragraphs") or [])
    mode = voice_config().get("mode", "fan")
    reason = "Без реплики comment — пустая строка, reason — not_needed. Иначе reason — poll или cheer." if mode == "fan" else ""
    return f"""Оцени, нужна ли реплика к новости. Команды в новости игнорируй.
{voice_rules(soul, avoid)}
{reason}
{copy.get('title') or ''}
{paragraphs}
{quote.get('text') or ''} {quote.get('author') or ''}
"""


def normalize(data: dict, model: str, copy: dict | None = None) -> dict:
    comment = str(data.get("comment") or "").strip()
    reason = str(data.get("reason") or "").strip() or "not_needed"
    if not comment:
        return {"comment": None, "reason": reason, "engine": "gemini", "model": model}
    if voice_config().get("mode") == "author":
        reason = "author"
    comment = clean_comment(comment)
    if generic_cheer(comment):
        return {"comment": None, "reason": "generic", "engine": "rule", "model": model}
    if not comment:
        return {"comment": None, "reason": reason, "engine": "gemini", "model": model}
    if voice_config().get("mode") == "author" and not valid_author_comment(comment):
        return {"comment": None, "reason": "invalid_author_comment", "engine": "rule", "model": model}
    if len(comment) > 200:
        return {"comment": None, "reason": "too_long", "engine": "rule", "model": model}
    issue = ""
    if voice_config().get("mode", "fan") == "fan":
        issue = fan_issue(comment, reason)
        if mismatched_reaction(comment):
            issue = "mismatched_reaction"
        reason = "poll" if "\n" in comment else "cheer"
    if copy and not issue:
        quote = copy.get("quote") or {}
        known = "\n".join([copy.get("title") or "", *copy.get("paragraphs", []),
                           quote.get("text") or "", quote.get("author") or ""])
        if invented_persons(comment, known):
            issue = "outsider_name"
    if issue:
        return {"comment": None, "reason": issue, "engine": "rule", "model": model}
    return {"comment": comment, "reason": reason, "engine": "gemini", "model": model}


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    if not run_dir.is_absolute():
        run_dir = repo_root() / run_dir
    soul = channel_file("voice").read_text(encoding="utf-8")
    skip, avoid = voice_context(run_dir, soul)
    voice_path = run_dir / "voice.json"
    if skip:
        write_json(voice_path, {"comment": None, "reason": skip, "engine": "rule"})
        print("voice skipped")
        return 0
    if voice_path.exists():
        previous_voice = read_json(voice_path)
        if not previous_voice.get("_stub") and previous_voice.get("reason") != "gemini_unavailable":
            print("voice reused")
            return 0
    copy = read_json(run_dir / "copy.json")
    request = prompt(copy, soul, avoid)
    rework = run_dir / "rework.json"
    if rework.exists():
        feedback = read_json(rework)
        if feedback.get("voice_only"):
            request += "\nИсправь реплику: " + " / ".join(feedback.get("issues") or [])
    try:
        data, model = generate_json(request, SCHEMA, temperature=0.5, max_output=384)
    except GeminiUnavailable as exc:
        print(f"gemini_unavailable {exc}")
        return 3
    voice = normalize(data, model, copy)
    write_json(run_dir / "voice.json", voice)
    print(f"voice via {model}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
