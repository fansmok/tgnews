#!/usr/bin/env python3
"""Собирает обложку один раз. Новая подпись не открывает вторую задачу Kie."""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

import httpx
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.art import card_facts, cover_plan, matches_cover, prompt_profile, reference_style  # noqa: E402
from newsagent.card_layout import copy_key  # noqa: E402
from newsagent.branding import badge_label, infographic_side, pick_template  # noqa: E402
from newsagent.checks import draft_fingerprint, placeholder_title  # noqa: E402
from newsagent.channel import resolve_reference  # noqa: E402
from newsagent.flux import (  # noqa: E402
    FluxUnavailable, build_prompt, infographic_prompt, load_model, non_retryable_error, publication_render,
    render_card, render_infographic,
)
from newsagent.gemini import GeminiUnavailable  # noqa: E402
from newsagent.kie_claims import ClaimBlocked  # noqa: E402
from newsagent.kie_jobs import SlotSpent, adopt_kie_receipt, is_replacement, replacement_allowed  # noqa: E402
from newsagent.runtime import file_lock, load_dotenv, publication_allowed, read_json, write_json  # noqa: E402
from newsagent.vision import STORY_TYPES, complete_captions, ambiguous_line_breaks, board_error, is_infographic, label_for, player_fields_reordered, read_board  # noqa: E402


def _error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP_{exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return type(exc).__name__
    return (str(exc) or type(exc).__name__)[:300]


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fallback_reason(run_dir: Path, reason: str) -> str:
    """В сводку передаём только код причины, без ответа провайдера и адресов."""
    message = reason.casefold()
    if "kie_api_key is empty" in message:
        return "missing_key"
    if "channel style reference" in message:
        return "missing_reference"
    if any(term in message for term in ("credit", "balance", "billing", "payment", "top up", "http_402")):
        return "credits"
    if any(term in message for term in ("access denied", "forbidden", "api key", "invalid api", "http_401", "http_403")):
        return "access"
    path = run_dir / "kie-job.json"
    if path.is_file():
        status = read_json(path).get("status")
        if status == "creating":
            return "create_unconfirmed"
        if status == "pending":
            return "result_unconfirmed"
        if status == "fail":
            return "generation_failed"
    return "upload_failed" if "upload" in message else "unavailable"


def compose(run_dir: Path, *, refresh_only: bool = False) -> int:
    with file_lock(run_dir / ".compose.lock"):
        return _compose(run_dir, refresh_only=refresh_only)


def _compose(run_dir: Path, *, refresh_only: bool) -> int:
    story = read_json(run_dir / "story.json")
    photo = read_json(run_dir / "photo.json")
    copy = read_json(run_dir / "copy.json")
    kind_path = run_dir / "photo-kind.json"
    kind = read_json(kind_path) if kind_path.exists() else {}
    src = run_dir / photo["file"]
    out = run_dir / "designed.jpg"
    design_path = run_dir / "design.json"
    source_hash = _hash(src)
    if (photo.get("sha256", source_hash) != source_hash or
            any(item.get("story_url", story.get("url")) != story.get("url") for item in (photo, kind))):
        print("DESIGN_FAILED фотография или распознавание относятся к другой новости")
        return 1
    if design_path.exists():
        previous = read_json(design_path)
        same = previous.get("story_url") == story.get("url") and previous.get("source_hash", source_hash) == source_hash
        if not same:
            print("DESIGN_FAILED source changed, use a fresh run")
            return 1
        if previous.get("status") == "ok":
            if not out.is_file() or (previous.get("card_hash") and previous["card_hash"] != _hash(out)):
                print("DESIGN_FAILED missing or modified card")
                return 1
            if previous.get("render_mode") == "full_ai":
                if not previous.get("card_hash") or not matches_cover(previous, story, copy, kind):
                    print("DESIGN_FAILED изменились надписи или данные на готовой обложке")
                    return 1
                if previous.get("copy_key") != copy_key(copy):
                    # Правка абзаца не меняет пиксели. Новый текст ещё должен пройти обе проверки.
                    write_json(design_path, {**previous, "copy_key": copy_key(copy)})
            elif previous.get("layout_version") and previous.get("copy_key") != copy_key(copy):
                print("DESIGN_FAILED изменился текст старой обложки")
                return 1
            elif previous.get("fallback") == "source" and _hash(out) != source_hash:
                print("DESIGN_FAILED modified source fallback")
                return 1
            print(f"reused {previous.get('engine')} template={previous.get('template')}")
            return 0
        if previous.get("status") == "fail":
            # Финальный брак не снимается повторным запуском compose или --force.
            print(f"DESIGN_FAILED {previous.get('flux_error') or 'already failed'}")
            return 1

    if refresh_only:
        print("DESIGN_FAILED no existing cover")
        return 1
    if (run_dir / "slot-plan.json").exists() or run_dir.parent.name == "runs":
        approval = run_dir / "text-approval.json"
        if not approval.is_file() or read_json(approval).get("review_hash") != draft_fingerprint(run_dir):
            print("DESIGN_FAILED нужно одобрение критиком текущего текста и исходника")
            return 1
    with Image.open(src) as original:
        width, height = original.size
        source_size = ImageOps.exif_transpose(original).size
    spec = load_model(run_dir, str(story.get("url") or run_dir.name))
    headline = (copy.get("title") or story.get("title") or "").strip()
    if placeholder_title(headline):
        print("DESIGN_FAILED вместо заголовка осталась заглушка")
        return 1
    template = "infographic" if is_infographic(kind) else pick_template(story, copy)
    board = template == "infographic"
    side = infographic_side() if board else 600
    meta = {
        "story_url": story.get("url"), "source_file": photo["file"], "source_hash": source_hash,
        "source_width": width, "source_height": height,
        "template": template, "width": side, "height": side,
        "size_id": "telegram-infographic" if board else "telegram-600",
        "engine": spec["id"], "headline": headline, "prompt_profile": prompt_profile(spec),
        "badge": label_for(kind) if board else badge_label(story, copy, template),
    }

    def fail(reason: str) -> int:
        out.unlink(missing_ok=True)
        write_json(design_path, {**meta, "status": "fail", "file": "", "flux_error": reason})
        print(f"DESIGN_FAILED {reason}")
        return 1

    def stop_cover(status: str) -> int:
        write_json(run_dir / "cover-stop.json", {"status": status})
        print(f"NO_COVER {status}")
        return 2

    def original_photo(reason: str, *, spent: bool = False) -> int:
        # Оригинал не имеет макета Kie. Никогда не переносить на него координаты чужой карточки.
        meta.pop("slots", None)
        if spent:
            if not replacement_allowed(run_dir):
                return stop_cover("slot_busy")
            meta["fallback_reason"] = "slot_budget"
        elif not meta.get("fallback_reason"):
            meta["fallback_reason"] = _fallback_reason(run_dir, reason)
        out.write_bytes(src.read_bytes())
        write_json(design_path, {
            **meta, "engine": "photo", "fallback": "source", "status": "ok",
            "file": out.name, "width": width, "height": height, "flux_error": reason,
        })
        print(f"SOURCE_PHOTO {width}x{height} reason={meta['fallback_reason']}")
        return 0

    if kind.get("source_hash", source_hash) != source_hash:
        return fail("распознавание относится к другому изображению")
    if kind.get("needs_source_board"):
        return fail("нет проверенных строк исходной инфографики")
    context_path = run_dir / "context.json"
    opened_live = read_json(context_path).get("publish_allow") if context_path.is_file() else None
    if opened_live is not None and opened_live is not publication_allowed():
        print("DESIGN_FAILED режим публикации изменился, нужен новый выпуск")
        return 1
    if opened_live is False:
        meta["fallback_reason"] = "dry_run"
        return original_photo("в пробном выпуске генерация отключена")
    if board:
        meta.update(subtype=kind.get("subtype"), numbers_ok=False)
        # Поддерживаем старые прогоны и прямой вызов без предварительного OCR.
        if not kind.get("board_from_source"):
            if not os.environ.get("KIE_API_KEY", "").strip():
                return original_photo("KIE_API_KEY is empty")
            try:
                kind.update(read_board(src, source=True))
            except GeminiUnavailable:
                if not (kind.get("data_complete") and kind.get("facts")):
                    return fail("исходник не прочитан: GeminiUnavailable")
            except Exception as exc:
                return fail(f"исходник не прочитан: {_error(exc)}")
            kind["board_from_source"] = True
            write_json(kind_path, kind)
        if not kind.get("data_complete") or not kind.get("facts"):
            if not os.environ.get("KIE_API_KEY", "").strip():
                return original_photo("KIE_API_KEY is empty")
            return fail("исходная таблица прочитана не полностью")
        if kind.get("subtype") in STORY_TYPES and not complete_captions(kind):
            return fail("нет отдельных полных подписей кадров")
        meta["numbers_before"] = kind.get("numbers") or []
    try:
        if is_replacement(run_dir, story, source_hash):
            return original_photo("единственная попытка этой минуты уже использована", spent=True)
    except FluxUnavailable as exc:
        return fail(_error(exc))
    preferred = reference_style(template, meta["badge"], kind, source_size, story.get("url") or source_hash)
    try:
        style, reference = resolve_reference(preferred)
        meta.update(reference_style=style, reference_file=reference.name, reference_hash=_hash(reference))
    except (OSError, ValueError, TypeError, KeyError):
        return original_photo("channel style reference is unavailable")
    if style != preferred:
        meta["unavailable_reference"] = preferred
    try:
        plan = cover_plan(story, copy, kind)
        # У full_ai нет фиксированных координат. Важны надписи и полные строки.
        layout = {"reference_style": style}
        if board:
            if not all(plan.get(field) for field in ("headline", "badge", "footer", "rows_hash")):
                return fail("неполное задание инфографики")
            prompt = infographic_prompt(kind, plan["headline"], model=spec, layout=layout)
        else:
            prompt = build_prompt(story, copy, template, card_facts(story, copy), model=spec,
                                  layout=layout, kind=kind, source_size=source_size)
    except (ValueError, OSError) as exc:
        return fail(_error(exc))
    if len(prompt) > 20000:
        return fail("промпт не помещается целиком, обрезать данные нельзя")
    titles = [line.removeprefix("Заголовок:").strip() for line in prompt.splitlines() if line.startswith("Заголовок:")]
    if titles != [plan["headline"]] or placeholder_title(plan["headline"]):
        return fail("в промпте нет точного заголовка одобренной новости")
    meta["input_hash"] = hashlib.sha256((source_hash + meta["reference_hash"] + spec["id"] + prompt).encode()).hexdigest()
    (run_dir / "design-prompt.txt").write_text(prompt, encoding="utf-8")

    def render_kie() -> dict:
        if not reference.is_file():
            raise FluxUnavailable("channel style reference is missing")
        with publication_render(run_dir):
            if board:
                return render_infographic(src, reference, prompt, out, side, model=spec)
            return render_card(src, reference, prompt, out, model=spec)

    try:
        flux = render_kie()
        if not out.is_file():
            return fail("генератор вернул результат без файла")
    except ClaimBlocked as exc:
        reason = str(exc)
        # Бронь другой VM не даёт права опубликовать сырой кадр поверх её работы.
        # Проверяем доступные квитанции под блокировкой, не ждём локальный файл на чужой машине.
        recovered = reason in {"slot_busy", "already_reserved", "duplicate"} and adopt_kie_receipt(
            run_dir, source_hash, wait=True,
        )
        if recovered:
            try:
                flux = render_kie()
                if not out.is_file():
                    return fail("генератор вернул результат без файла")
            except ClaimBlocked:
                if adopt_kie_receipt(run_dir, source_hash, wait=False):
                    try:
                        flux = render_kie()
                        if not out.is_file():
                            return fail("генератор вернул результат без файла")
                    except ClaimBlocked:
                        if replacement_allowed(run_dir):
                            return original_photo(reason, spent=True)
                        return fail("новость уже зарезервирована для другой минуты")
                    except SlotSpent:
                        return original_photo("единственная попытка этой минуты уже использована", spent=True)
                    except Exception as inner_exc:
                        if isinstance(inner_exc, (FluxUnavailable, httpx.HTTPError)) or non_retryable_error(str(inner_exc)):
                            return original_photo(_error(inner_exc))
                        return fail(_error(inner_exc))
                else:
                    if replacement_allowed(run_dir):
                        return original_photo(reason, spent=True)
                    return fail("новость уже зарезервирована для другой минуты")
            except SlotSpent:
                return original_photo("единственная попытка этой минуты уже использована", spent=True)
            except Exception as retry_exc:
                if isinstance(retry_exc, (FluxUnavailable, httpx.HTTPError)) or non_retryable_error(str(retry_exc)):
                    return original_photo(_error(retry_exc))
                return fail(_error(retry_exc))
        elif reason == "duplicate":
            if replacement_allowed(run_dir):
                return original_photo(reason, spent=True)
            return fail("новость уже зарезервирована для другой минуты")
        else:
            return stop_cover(reason)
    except SlotSpent:
        return original_photo("единственная попытка этой минуты уже использована", spent=True)
    except Exception as exc:
        if isinstance(exc, (FluxUnavailable, httpx.HTTPError)) or non_retryable_error(str(exc)):
            return original_photo(_error(exc))
        return fail(_error(exc))

    meta.update(engine=flux["model"], model_label=flux.get("model_label") or spec["label"],
                task_id=flux["task_id"], resolution=flux.get("resolution", "1K"))
    meta.update(plan, render_mode="full_ai", copy_key=copy_key(copy), card_hash=_hash(out))
    if board:
        # Если Kie уже ответила, ошибка сверки никогда не разрешает исходник.
        try:
            # Модель выбирает расположение сама. Читаем весь квадрат, отделяя
            # редакционные надписи от области данных в том же запросе Vision.
            after = read_board(out)
            error = board_error(kind, after, cover=plan)
            meta.update(numbers_after=after["numbers"], rows_ok=not error, rows=len(kind["facts"]))
        except GeminiUnavailable as exc:
            # Сервис недоступен. Файл оставляем для независимой расшифровки критиком.
            if not (run_dir / "text-approval.json").is_file():
                return fail(f"не удалось проверить данные: {_error(exc)}")
            meta.update(board_review="critic", rows_ok=False, rows=len(kind["facts"]))
        except Exception as exc:
            return fail(f"не удалось проверить данные: {_error(exc)}")
        else:
            if error:
                if not (run_dir / "text-approval.json").is_file() or not ambiguous_line_breaks(kind, after, plan):
                    return fail(error)
                meta.update(board_review="critic", board_reason="line_breaks")
            else:
                if player_fields_reordered(kind, after):
                    meta["profile_reordered"] = True
                meta["numbers_ok"] = True
    write_json(design_path, {**meta, "status": "ok", "file": out.name})
    print(f"designed template={template} reference={style} {side}x{side}")
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--force", action="store_true", help="для совместимости, не разрешает повторную оплату")
    parser.add_argument("--refresh-text", action="store_true", help="сверка текста готовой обложки без запросов и правки пикселей")
    args = parser.parse_args()
    run_dir = args.run_dir
    if not (run_dir / "copy.json").exists():
        print("ERROR copy.json is required before design")
        return 1
    return compose(run_dir, refresh_only=args.refresh_text)


if __name__ == "__main__":
    raise SystemExit(main())
