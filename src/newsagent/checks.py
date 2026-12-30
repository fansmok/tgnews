from __future__ import annotations

import hashlib
import html as html_lib
import re
from datetime import datetime
from pathlib import Path

from PIL import Image

from newsagent.art import matches_cover
from newsagent.branding import infographic_side
from newsagent.card_layout import copy_key
from newsagent.channel import load as channel_config, moment_hours, profile_version, valid_author_comment, voice as voice_config
from newsagent.caption import contains_ad, looks_like_audience_poll, longest_common_run, mostly_cyrillic, render_post
from newsagent.copytext import (
    invented_persons,
    list_teaser_without_names,
    quote_off_plot,
    reaction_missing_words,
    repeats_quote,
    restates_title,
    statement_missing_content,
    value_update_without_amount,
)
from newsagent.emoji_sync import ALLOWED_PACKS
from newsagent.editing import ranking_issue, short_ranking, wording_issue
from newsagent.reactions import fan_issue, has_foreign_emoji, mismatched_reaction, sensitive_story
from newsagent.lexicon import find_ids, is_roundup, load_lexicon, scope_issue
from newsagent.runtime import memory_dir, now_msk, parse_iso, profile_id, read_json, repo_root
from newsagent.tg_sources import stale_reason
from newsagent.vision import STORY_TYPES, picture_context_issue, unsupported_reaction

GENERIC_TAGS = {
    "football",
    "trophy",
    "quote",
    "conflict",
    "record",
    "news",
    "goal",
    "injury",
    "transfer",
    "contract",
    "red-card",
    "yellow-card",
    "penalty",
    "referee",
    "var",
    "debut",
    "sack",
    "lineup",
    "result",
}


def _fail(checks: dict, key: str, detail: str) -> None:
    checks[key] = {"status": "FAIL", "detail": detail}


def _ok(checks: dict, key: str, detail: str = "ok") -> None:
    checks[key] = {"status": "PASS", "detail": detail}


def run_matches_profile(run_dir: Path) -> bool:
    context = run_dir / "context.json"
    actual = read_json(context).get("profile", "football") if context.is_file() else "football"
    return actual == profile_id()


def placeholder_title(title: str) -> bool:
    words = " ".join(re.findall(r"\w+", title.casefold()))
    return words in {"", "заголовок", "заголовок новости", "тестовый заголовок", "тест", "test",
                     "test title", "test headline", "headline", "title", "placeholder"}


def approved_cover_run(run_dir: Path) -> bool:
    """Платный доступ только из открытого выпуска активного канала после APPROVE_TEXT."""
    if run_dir.resolve().parent != (memory_dir(repo_root()) / "runs").resolve():
        return False
    if any((run_dir / name).exists() for name in (
        "critic.json", "cover-stop.json", "publish-result.json", "design.json"
    )):
        return False
    try:
        context = read_json(run_dir / "context.json")
        machine = read_json(run_dir / "machine.json")
        approval = read_json(run_dir / "text-approval.json")
        return (
            context.get("run_id") == run_dir.name and context.get("profile") == profile_id()
            and context.get("publish_allow") is True
            and machine.get("phase") == "draft" and machine.get("status") == "PASS"
            and bool(read_json(run_dir / "slot-plan.json").get("publish_at"))
            and bool(str(read_json(run_dir / "story.json").get("url") or "").strip())
            and approval.get("review_hash") == draft_fingerprint(run_dir)
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def draft_fingerprint(run_dir: Path) -> str:
    """Разрешение на расход действительно только для проверенного текста, исходника и минуты."""
    if not run_matches_profile(run_dir):
        raise ValueError("Профиль выпуска отличается от активного")
    digest = hashlib.sha256(("draft:" + profile_version()).encode())
    photo = read_json(run_dir / "photo.json")
    for name in ("story.json", "copy.json", "emoji.json", "voice.json", "caption.json",
                 "slot-plan.json", "memory-decision.json", "photo.json", photo["file"],
                 "photo-kind.json", "kie-model.json"):
        path = run_dir / name
        if name in ("photo-kind.json", "kie-model.json") and not path.exists():
            continue
        digest.update(name.encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def review_fingerprint(run_dir: Path) -> str:
    """Вердикт относится к конкретным исходнику, тексту и картинке. Время сверяется отдельно."""
    if not run_matches_profile(run_dir):
        raise ValueError("Профиль выпуска отличается от активного")
    digest = hashlib.sha256(profile_version().encode())
    design = read_json(run_dir / "design.json")
    for name in ("story.json", "caption.json", "design.json", design["file"], "copy.json", "emoji.json", "voice.json"):
        digest.update(hashlib.sha256((run_dir / name).read_bytes()).digest())
    if (run_dir / "photo-kind.json").exists():
        digest.update(hashlib.sha256((run_dir / "photo-kind.json").read_bytes()).digest())
    if design.get("source_file") and design["source_file"] != design["file"]:
        digest.update(hashlib.sha256((run_dir / design["source_file"]).read_bytes()).digest())
    return digest.hexdigest()


def board_review_ok(run_dir: Path, verdict: dict) -> bool:
    """При сбое Vision тот же алгоритм сверяет независимую расшифровку критика."""
    from newsagent.vision import board_error

    design = read_json(run_dir / "design.json")
    if design.get("board_review") != "critic":
        return True
    actual = verdict.get("board")
    if not isinstance(actual, dict) or actual.get("data_complete") is not True:
        return False
    for key in ("numbers", "facts"):
        if not isinstance(actual.get(key), list) or not all(isinstance(v, str) for v in actual[key]):
            return False
    if not all(isinstance(actual.get(k), str) for k in ("headline", "footer", "badge")):
        return False
    return not board_error(read_json(run_dir / "photo-kind.json"), actual, cover=design)


def critic_approved(run_dir: Path) -> bool:
    try:
        verdict = read_json(run_dir / "critic.json")
        return (verdict.get("verdict") == "PASS" and not verdict.get("target") and not verdict.get("issues")
                and verdict.get("review_hash") == review_fingerprint(run_dir) and board_review_ok(run_dir, verdict))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _figures(text: str) -> set[str]:
    text = re.sub(r"(?<=\d)[ \u00a0\u202f](?=\d{3}\b)", "", text)
    return {n.replace(",", ".") for n in re.findall(r"\d+(?:[.,]\d+)?", text)}


def reaction_issue(copy: dict) -> str:
    """Без слов первой стороны или сути заявления этот сюжет не выпускаем."""
    title = (copy.get("title") or "").strip()
    paragraphs = [part.strip() for part in copy.get("paragraphs") or [] if part and part.strip()]
    quote = copy.get("quote") if isinstance(copy.get("quote"), dict) else None
    missing = reaction_missing_words(title, paragraphs, quote)
    if missing:
        return f"нет слов {missing}"
    if statement_missing_content(title, paragraphs, quote):
        return "заявление без содержания: не сказано, что заявлено"
    return ""


def freshness_issue(story: dict, slot_at: datetime, rewritten: str = "", design: dict | None = None) -> str:
    """Одинаковый срок годности при отборе карточки, выпуске и переносе отложки."""
    try:
        published = parse_iso(story["published_at"]) if story.get("published_at") else None
    except (ValueError, TypeError):
        return "invalid_date"
    ages = [float(story["age_hours"])] if isinstance(story.get("age_hours"), (int, float)) else []
    if published is not None:
        ages.append((slot_at - published).total_seconds() / 3600)
    age = max(ages) if ages else None
    image_kind = (story.get("image_facts") or {}).get("subtype")
    if (story.get("action") in {"lineup", "result"} or image_kind in {"lineup", "results"}
            or (design or {}).get("subtype") in {"lineup", "results"}):
        if not published or age is None or not 0 <= age <= moment_hours():
            return "match_at_slot"
    for text in (rewritten, story.get("post_text") or "", story.get("title") or ""):
        issue = stale_reason(text, age, published=published, now=slot_at)
        if issue:
            return issue
    if published and published > slot_at:
        return "future"
    return ""


def machine_check(run_dir: Path, *, draft: bool = False) -> dict:
    checks: dict[str, dict] = {}
    required = [
        "story.json",
        "copy.json",
        "emoji.json",
        "voice.json",
        "photo.json",
        "slot-plan.json",
        "memory-decision.json",
    ]
    if not draft:
        required.extend(["design.json", "photo-review.json"])
    for name in required:
        if not (run_dir / name).exists():
            _fail(checks, name, "missing")
        else:
            _ok(checks, name)
    if any(item["status"] == "FAIL" for item in checks.values()):
        return {"status": "FAIL", "checks": checks}

    if not run_matches_profile(run_dir):
        _fail(checks, "profile", "выпуск принадлежит другому каналу")
        return {"status": "FAIL", "checks": checks}
    story = read_json(run_dir / "story.json")
    copy = read_json(run_dir / "copy.json")
    kind_path = run_dir / "photo-kind.json"
    if kind_path.is_file() and read_json(kind_path).get("needs_source_board"):
        _fail(checks, "source_board", "нет полной расшифровки исходной инфографики")
    emoji = read_json(run_dir / "emoji.json")
    voice = read_json(run_dir / "voice.json")
    photo = read_json(run_dir / "photo.json")
    design = {} if draft else read_json(run_dir / "design.json")
    plan = read_json(run_dir / "slot-plan.json")
    memory = read_json(run_dir / "memory-decision.json")
    lexicon = load_lexicon()
    club_ids = {item["id"] for item in lexicon["clubs"]}

    if memory.get("duplicate"):
        _fail(checks, "memory", "story already published")
    else:
        _ok(checks, "memory")

    title = (copy.get("title") or "").strip()
    paragraphs = [part.strip() for part in copy.get("paragraphs") or [] if part and part.strip()]
    if not title or len(title) > 120:
        _fail(checks, "title", "empty or longer than 120")
    elif placeholder_title(title):
        _fail(checks, "title", "вместо заголовка осталась заглушка")
    else:
        _ok(checks, "title")
    telegram = story.get("source_kind") == "telegram"
    source_post = story.get("post_text") or "\n".join(filter(None, (story.get("title"), story.get("summary"))))
    rows = short_ranking(source_post) if telegram else []
    if rows and (issue := ranking_issue(rows, paragraphs)):
        _fail(checks, "paragraphs", issue)
    elif len(paragraphs) > (len(rows) or 3) or any(len(part) > 320 for part in paragraphs):
        _fail(checks, "paragraphs", "too many or a paragraph is longer than 320")
    elif any(restates_title(title, part) for part in paragraphs):
        _fail(checks, "paragraphs", "paragraph repeats the title")
    elif list_teaser_without_names(title, paragraphs, copy.get("source_text") or ""):
        _fail(checks, "subject", "list or ranking without player or coach names in text")
    else:
        _ok(checks, "paragraphs", str(len(paragraphs)))
    if value_update_without_amount(title, paragraphs, (copy.get("quote") or {}).get("text") or ""):
        _fail(checks, "figures", "новость из цифр без самой цифры")
    else:
        _ok(checks, "figures")

    quote_body = (copy.get("quote") or {}).get("text") or ""
    quote_author = (copy.get("quote") or {}).get("author") or ""
    facts = (story.get("image_facts") or {}).get("facts") or []
    original = story.get("post_text") if telegram else copy.get("source_text")
    source_text = "\n".join(part for part in (story.get("title"), story.get("summary"), original, *facts) if part)
    rewritten = " ".join([title, *paragraphs, quote_body, quote_author])
    if profile_id() != "football":
        scope = scope_issue(" ".join(str(story.get(k) or "") for k in ("title", "summary", "post_text")))
        if scope:
            _fail(checks, "scope", scope)
    image = story.get("image_facts") or {}
    if issue := picture_context_issue(image, rewritten):
        _fail(checks, "wording", issue)
    elif image.get("subtype") in STORY_TYPES:
        for category in ("stars", "clubs"):
            entries = lexicon.get(category) or []
            expected = set(find_ids(" ".join(facts), entries))
            if expected.difference(find_ids(rewritten, entries)):
                _fail(checks, "wording", "Восстанови имена участников и названия команд из подписей кадров.")
                break
    if telegram:
        if issue := wording_issue(source_text, " ".join([title, *paragraphs])):
            _fail(checks, "wording", issue)
        extra = _figures(rewritten + "\n" + (voice.get("comment") or "")) - _figures(source_text)
        if extra:
            _fail(checks, "source_numbers", "в источнике нет чисел: " + ", ".join(sorted(extra)))
        else:
            _ok(checks, "source_numbers")
    if mostly_cyrillic(source_text):
        invented = invented_persons(rewritten, source_text)
        if invented:
            _fail(checks, "people", "в тексте человек не из источника: " + ", ".join(invented))
        else:
            _ok(checks, "people")
    else:
        _ok(checks, "people", "source not russian")
    slot_at = parse_iso(plan["publish_at"]) if plan.get("publish_at") else now_msk()
    stale = freshness_issue(story, slot_at, rewritten, design)
    if stale:
        _fail(checks, "stale", stale)
    else:
        _ok(checks, "stale")
    if is_roundup(story.get("title") or "", story.get("summary") or "", copy.get("source_text") or ""):
        _fail(checks, "digest", "подборка нескольких новостей: фото обложки не про выбранную строку")
    else:
        _ok(checks, "digest")
    if contains_ad(rewritten) or contains_ad(voice.get("comment") or ""):
        _fail(checks, "ads_in_text", "promo or ad wording")
    elif looks_like_audience_poll(title, paragraphs):
        _fail(checks, "ads_in_text", "audience poll is not a news post")
    else:
        _ok(checks, "ads_in_text")
    run = longest_common_run(source_text, rewritten)
    if mostly_cyrillic(source_text):
        _ok(checks, "plagiarism", "russian source, light edit")
    elif run >= 7:
        _fail(checks, "plagiarism", f"common word run {run}")
    else:
        _ok(checks, "plagiarism", f"run {run}")
    comment = (voice.get("comment") or "").strip()
    comment_people = invented_persons(comment, f"{rewritten}\n{source_text}") if comment else []
    mode = voice_config().get("mode", "fan")
    if comment and (sensitive_story(story, copy) or voice_config().get("rate") == 0):
        _fail(checks, "comment", "для этой новости реплики и опросы исключены")
    elif comment and unsupported_reaction(image, comment):
        _fail(checks, "comment", "не приписывай герою реакцию по снимку")
    elif comment and mode == "off":
        _fail(checks, "comment", "комментарии выключены для этого канала")
    elif comment and mode == "author" and (voice.get("reason") != "author" or not valid_author_comment(comment)):
        _fail(checks, "comment", "нужна короткая авторская оценка без подписи, реакций и опроса")
    elif comment and has_foreign_emoji(comment):
        _fail(checks, "comment", "emoji outside the reaction list")
    elif comment and mismatched_reaction(comment):
        _fail(checks, "comment", f"смеющийся знак под согласием: {mismatched_reaction(comment)}")
    elif comment_people:
        _fail(checks, "comment", "в реплике человек не из новости: " + ", ".join(comment_people))
    elif comment and mode == "fan" and fan_issue(comment, voice.get("reason", "")):
        _fail(checks, "comment", "нужна одна короткая строка или опрос с двумя разными реакциями и позициями")
    elif comment and len(comment) > 200:
        _fail(checks, "comment", "longer than 200")
    else:
        _ok(checks, "comment", "none" if not comment else str(len(comment)))

    quote = copy.get("quote")
    quote_text = (quote or {}).get("text") or ""
    if repeats_quote(title, paragraphs, quote_text):
        _fail(checks, "repeat", "quote is already in the title or paragraph")
    elif any(restates_title(title, part) for part in paragraphs):
        _fail(checks, "repeat", "paragraph repeats the title")
    else:
        _ok(checks, "repeat")
    issue = reaction_issue(copy)
    if issue:
        _fail(checks, "reaction", issue)
    else:
        _ok(checks, "reaction")
    if quote and quote_off_plot(title, paragraphs, quote if isinstance(quote, dict) else None):
        _fail(checks, "quote", "цитата не про этот сюжет")
    elif quote:
        text = quote_text.strip()
        if not text or text[0] in "\"“”":
            _fail(checks, "quote", "quote must use guillemets at render time and have text")
        else:
            _ok(checks, "quote")
    else:
        _ok(checks, "quote", "none")

    photo_path = run_dir / (photo.get("file") or "")
    if photo.get("status") != "ok" or not photo_path.is_file():
        _fail(checks, "photo", "missing image file")
    elif photo.get("story_url") and photo["story_url"] != story.get("url"):
        _fail(checks, "photo", "photo belongs to another story")
    elif telegram and story.get("image_urls") and photo.get("source_url") not in story["image_urls"]:
        _fail(checks, "photo", "photo is not from this Telegram post")
    elif photo.get("sha256") and hashlib.sha256(photo_path.read_bytes()).hexdigest() != photo["sha256"]:
        _fail(checks, "photo", "downloaded image changed")
    elif int(photo.get("width") or 0) < 320 or int(photo.get("height") or 0) < 320:
        _fail(checks, "photo", "image too small")
    else:
        _ok(checks, "photo")

    if not draft:
        _check_design(run_dir, checks, design, story, copy, photo_path)

    raw_title_emoji = emoji.get("title_emoji") or {}
    title_emojis = raw_title_emoji if isinstance(raw_title_emoji, list) else [raw_title_emoji]
    all_title_tags: set[str] = set()
    for idx, title_emoji in enumerate(title_emojis):
        emoji_id = str(title_emoji.get("custom_emoji_id") or "")
        tags = set(title_emoji.get("tags") or [])
        all_title_tags |= tags
        set_name = title_emoji.get("set_name") or ""
        check_name = "emoji" if len(title_emojis) == 1 else f"emoji_{idx}"
        if set_name == "unicode_fallback" and not emoji_id:
            _ok(checks, check_name)
            all_title_tags |= tags
            continue
        if set_name not in ALLOWED_PACKS:
            _fail(checks, check_name, "emoji pack is not allowed")
        elif not emoji_id.isdigit():
            _fail(checks, check_name, "title custom emoji id missing")
        elif not tags:
            _fail(checks, check_name, "emoji has no tags")
        else:
            wrong = (tags & club_ids) - set(story.get("clubs") or [])
            allowed = set(story.get("clubs") or []) | set(story.get("competitions") or []) | GENERIC_TAGS | {story.get("action") or ""}
            club_pack = set_name == "FC_logos"
            if wrong:
                _fail(checks, check_name, "emoji belongs to another club")
            elif club_pack and not (tags & (set(story.get("clubs") or []) | set(story.get("competitions") or []))):
                _fail(checks, check_name, "club pack emoji is not tagged for this club")
            elif not (tags & allowed):
                _fail(checks, check_name, "emoji does not match the story")
            else:
                _ok(checks, check_name)

    catalog_path = Path(__file__).resolve().parents[2] / "shared" / "emoji-catalog.json"
    crests = channel_config().get("crests", True)
    if not crests and (len(title_emojis) != 1 or title_emojis[0].get("fallback") != channel_config()["icon"]
                        or title_emojis[0].get("set_name") != "unicode_fallback" or any(emoji.get("paragraph_emoji") or [])):
        _fail(checks, "emoji", "нужен знак из профиля канала")
    catalog = read_json(catalog_path) if crests and catalog_path.exists() else {"items": []}
    available = set()
    for item in catalog.get("items") or []:
        available |= set(item.get("tags") or []) & club_ids
    needed = {club for club in (story.get("clubs") or []) if club in available}
    if needed and not needed.issubset(all_title_tags):
        _fail(checks, "emoji_club_needed", "catalog has a club emoji that was not used")
    elif len(title_emojis) > 1 and needed:
        _ok(checks, "emoji_club_needed")

    for index, item in enumerate(emoji.get("paragraph_emoji") or []):
        if not item:
            continue
        item_tags = set(item.get("tags") or [])
        if item.get("set_name") not in ALLOWED_PACKS or not str(item.get("custom_emoji_id") or "").isdigit():
            _fail(checks, f"paragraph_emoji_{index}", "emoji pack is not allowed")
        else:
            wrong = (item_tags & club_ids) - set(story.get("clubs") or [])
            if wrong:
                _fail(checks, f"paragraph_emoji_{index}", "wrong club")
            else:
                _ok(checks, f"paragraph_emoji_{index}")

    post = {
        "title": title,
        "paragraphs": paragraphs,
        "bold_spans": copy.get("bold_spans") or [],
        "quote": quote,
        "comment": voice.get("comment"),
        "title_emoji": raw_title_emoji,
        "paragraph_emoji": emoji.get("paragraph_emoji") or [],
        "image_credit": "",
    }
    rendered = render_post(post)
    expected_title = f"<b>{html_lib.escape(title)}</b>"
    has_custom = any(str(te.get("custom_emoji_id") or "").isdigit() for te in title_emojis)
    if expected_title not in rendered["html"]:
        _fail(checks, "bold_title", "title is not bold")
    elif rendered["utf16_length"] > 1000:
        _fail(checks, "length", str(rendered["utf16_length"]))
    elif has_custom and "tg-emoji" not in rendered["html"]:
        _fail(checks, "emoji_render", "custom emoji tag missing")
    elif not emoji_id and (title_emoji.get("fallback") or "") not in rendered["html"]:
        _fail(checks, "emoji_render", "standard emoji missing from caption")
    else:
        _ok(checks, "caption", str(rendered["visible_length"]))
        if quote and ("<blockquote>" not in rendered["html"] or "«" not in rendered["html"]):
            _fail(checks, "quote_render", "instagram quote markup missing")
        else:
            _ok(checks, "quote_render")

    body = " ".join(paragraphs)
    bold_needed = [span for span in (copy.get("bold_spans") or []) if span]
    if not body:
        _ok(checks, "bold_spans", "title only")
    elif not bold_needed or any(span not in body for span in bold_needed):
        _fail(checks, "bold_spans", "put at least one key fact in the body and mark it")
    else:
        _ok(checks, "bold_spans")

    if not plan.get("publish_at"):
        _fail(checks, "slot", "no publish_at")
    else:
        _ok(checks, "slot", plan.get("reason") or "")

    status = "PASS" if all(item["status"] == "PASS" for item in checks.values()) else "FAIL"
    return {"status": status, "checks": checks, "caption": rendered}


def _check_design(run_dir: Path, checks: dict, design: dict, story: dict, copy: dict, photo_path: Path) -> None:
    photo_review = read_json(run_dir / "photo-review.json")
    design_path = run_dir / (design.get("file") or "")
    source_fallback = design.get("fallback") == "source"
    expected = (int(design.get("width") or 0), int(design.get("height") or 0)) if source_fallback else (600, 600)
    if not source_fallback and design.get("template") == "infographic":
        side = infographic_side()
        expected = (side, side)
    if design.get("status") != "ok" or not design_path.exists():
        _fail(checks, "design", "missing designed image")
    else:
        try:
            with Image.open(design_path) as image:
                size = image.size
                image.load()
        except Exception:
            _fail(checks, "design", "designed image cannot be opened")
        else:
            if size != expected:
                _fail(checks, "design", f"designed image is {size[0]}x{size[1]}, expected {expected[0]}x{expected[1]}")
            elif (design.get("layout_version") or design.get("render_mode") == "full_ai") and (
                design.get("copy_key") != copy_key(copy)
                or design.get("card_hash") != hashlib.sha256(design_path.read_bytes()).hexdigest()
            ):
                _fail(checks, "design", "версия обложки не соответствует тексту или файл заменён")
            elif design.get("render_mode") == "full_ai" and not matches_cover(
                design, story, copy, read_json(run_dir / "photo-kind.json") if (run_dir / "photo-kind.json").is_file() else {}
            ):
                _fail(checks, "design", "изменились надписи или данные на готовой обложке")
            elif design.get("engine") == "photo" and not source_fallback:
                _fail(checks, "design", "source photo was not redesigned")
            elif design.get("engine") == "infographic-frame":
                _fail(checks, "design", "infographic was framed instead of redrawn")
            elif design.get("story_url", story.get("url")) != story.get("url"):
                _fail(checks, "design", "card belongs to another story")
            elif design.get("source_hash") and (
                not photo_path.is_file() or hashlib.sha256(photo_path.read_bytes()).hexdigest() != design["source_hash"]
            ):
                _fail(checks, "design", "source image changed after design")
            elif source_fallback and (not photo_path.is_file() or design_path.read_bytes() != photo_path.read_bytes()):
                _fail(checks, "design", "fallback differs from the original")
            elif not source_fallback and (design.get("template") == "infographic" or story.get("visual") == "infographic") and (
                design.get("template") != "infographic" or not design.get("numbers_ok") or not design.get("rows_ok")
            ):
                if design.get("board_review") == "critic" and design.get("render_mode") == "full_ai" and design.get("template") == "infographic":
                    _ok(checks, "design", "файл готов к обязательной сверке строк при PASS")
                else:
                    _fail(checks, "design", "infographic rows or numbers were not checked")
            else:
                _ok(checks, "design", f"{size[0]}x{size[1]}")
    if photo_review.get("verdict") != "PASS":
        _fail(checks, "photo_review", "photo review is missing or not PASS")
    else:
        _ok(checks, "photo_review")
