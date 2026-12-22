#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.channel import file as channel_file  # noqa: E402
from newsagent.copytext import invented_persons  # noqa: E402
from newsagent.gemini import GeminiUnavailable, generate_json  # noqa: E402
from newsagent.reactions import ALLOWED_REACTIONS, clean_comment  # noqa: E402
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


def previous_post(run_dir: Path) -> dict | None:
    """Ритм по фактическому времени после переносов, без отвергнутых сюжетов."""
    here = _slot_key(run_dir)
    if not here:
        return None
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
    return read_json(max(earlier)[1]) if earlier else None


def used_symbols(comment: str | None) -> list[str]:
    return [symbol for symbol in ALLOWED_REACTIONS if symbol in (comment or "")]


def prompt(copy: dict, soul: str, avoid: list[str] | None = None) -> str:
    quote = copy.get("quote") or {}
    paragraphs = "\n".join(copy.get("paragraphs") or [])
    symbols = " ".join(ALLOWED_REACTIONS)
    avoid_line = f"В прошлом посте уже были {' '.join(avoid)} — возьми другие.\n" if avoid else ""
    return f"""Ты решаешь, нужна ли короткая реплика болельщика к уже написанной новости.
Саму новость не переписывай.

{soul}

По умолчанию реплика не нужна: comment пустой строкой, reason not_needed.
Пиши её, только если в новости есть настоящая развилка, о которой болельщики спорят: отставка, громкий трансфер, разгром, скандал, «кто прав». Нейтральная новость, анонс, мнение эксперта без спора, протокол — без реплики.
Если нужна, comment — готовый текст до 200 символов, reason — poll или cheer.
Отталкивайся от конкретной детали новости. Если фразу можно приклеить к любому матчу или переходу, оставь comment пустым. Не повторяй заголовок. Не добавляй рекламу, ссылки и @sportonkp.
Не называй игрока, тренера или клуб, которых нет в заголовке и тексте новости. Сравнение с человеком из другой команды, если источник его не упоминает, — выдумка: такую реплику не пиши, comment оставь пустым.
Эмодзи в реплике — только из этого списка реакций, другие знаки нельзя: {symbols}
{REACTION_MEANING}
Две позиции — два разных знака. {avoid_line}Публикация сама заменит эти знаки на анимированные из пака RestrictedEmoji. В текст пиши обычный символ.

Заголовок: {copy.get("title") or ""}
Текст:
{paragraphs}
Цитата: {quote.get("text") or ""}
Автор: {quote.get("author") or ""}
"""


def normalize(data: dict, model: str) -> dict:
    comment = str(data.get("comment") or "").strip()
    reason = str(data.get("reason") or "").strip() or "not_needed"
    if not comment:
        return {"comment": None, "reason": reason, "engine": "gemini", "model": model}
    comment = clean_comment(comment)
    if not comment:
        return {"comment": None, "reason": reason, "engine": "gemini", "model": model}
    if len(comment) > 220:
        return {"comment": None, "reason": "too_long", "engine": "rule", "model": model}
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
    if "STATUS: ready" not in soul:
        write_json(run_dir / "voice.json", {"comment": None, "reason": "voice_not_configured", "engine": "gemini"})
        print("voice skipped")
        return 0
    voice_path = run_dir / "voice.json"
    if voice_path.exists() and not (run_dir / "rework.json").exists():
        previous_voice = read_json(voice_path)
        if previous_voice.get("reason") != "gemini_unavailable":
            print("voice reused")
            return 0
    copy = read_json(run_dir / "copy.json")
    quote = copy.get("quote") or {}
    known = "\n".join(
        part
        for part in (
            copy.get("title") or "",
            "\n".join(copy.get("paragraphs") or []),
            quote.get("text") or "",
            quote.get("author") or "",
        )
        if part
    )
    previous = previous_post(run_dir)
    if previous and previous.get("comment"):
        write_json(run_dir / "voice.json", {"comment": None, "reason": "rhythm_previous_had_comment", "engine": "rule"})
        print("voice skipped: previous post already had a comment")
        return 0
    try:
        data, model = generate_json(prompt(copy, soul, used_symbols((previous or {}).get("comment"))), SCHEMA, temperature=0.5)
    except GeminiUnavailable as exc:
        print(f"gemini_unavailable {exc}")
        return 3
    voice = normalize(data, model)
    if voice.get("comment") and invented_persons(voice["comment"], known):
        voice = {
            "comment": None,
            "reason": "outsider_name",
            "engine": "rule",
            "model": voice.get("model") or model,
        }
    write_json(run_dir / "voice.json", voice)
    print(f"voice via {model}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
