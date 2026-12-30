"""Смысл сюжетных карточек и реплики. Только локальные изображения и ответы-заглушки."""
import sys
from pathlib import Path

import pytest
from PIL import Image

from newsagent import art, channel, flux, vision
from newsagent.caption import strip_ads
from newsagent.checks import draft_fingerprint, machine_check
from newsagent.lexicon import load_lexicon
from newsagent.profiles import validate
from newsagent.runtime import iso, now_msk, read_json, write_json
from newsagent.telegram_news import post_to_item

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import channel_profile
import compose_photo
import copy_workflow
import inspect_photo
import place_emoji
import write_copy
import write_voice

LEAD = "Месси не переживает и просто наслаждается жизнью"
PANELS = ["Роналду назвали Величайшим футболистом в истории на премии Globe Soccer Awards",
          "Фотка Месси в соцсетях спустя пару часов после церемонии"]
BOARD = {"kind": "poster", "subtype": "collage", "facts": PANELS, "data_complete": True,
         "news_in_image": True, "numbers": [], "language": "ru"}
TITLE = "На Globe Soccer Awards Роналду назвали величайшим футболистом в истории"
PARA = "Через пару часов после церемонии в соцсетях Месси появилось фото с отдыха."
POLL = "Премия закрыла спор о величайшем?\n🏆 — Выбрали по делу\n🤡 — Закрыли только церемонию"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    now = now_msk()
    story = post_to_item({"text": LEAD, "message_at": now, "photos": ["source"],
                          "url": "https://t.me/test/1"}, {"id": "test"}, now, 8, load_lexicon())
    assert story
    image = Image.new("RGB", (800, 800), "black")
    image.paste("white", (400, 0, 800, 800))
    image.save(tmp_path / "photo.jpg")
    write_json(tmp_path / "story.json", story)
    write_json(tmp_path / "photo.json", {"status": "ok", "file": "photo.jpg", "width": 800, "height": 800,
                                        "source_url": "source", "story_url": story["url"]})
    write_json(tmp_path / "slot-plan.json", {"publish_at": iso(now)})
    write_json(tmp_path / "memory-decision.json", {"duplicate": False})
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(tmp_path)])
    monkeypatch.setenv("KIE_API_KEY", "fake")
    monkeypatch.setattr(inspect_photo, "read_board", lambda *a, **kw: pytest.fail("duplicate OCR"))
    monkeypatch.setattr(write_voice, "generate_json", lambda *a, **kw: pytest.fail("extra voice request"))
    return tmp_path


def test_read_each_panel_once_before_copy_and_keep_it_on_both_covers(folder, monkeypatch):
    calls = []

    def ocr(prompt, schema, **kw):
        assert "collage" in prompt and kw["images"]
        calls.append("ocr")
        return dict(BOARD), "mock"

    def editor(prompt, schema, **kw):
        assert all(prompt.count(fact) == 1 for fact in PANELS)
        assert "одна цифра" not in write_copy.image_note({}, BOARD) and "voice" in schema["required"]
        assert channel.voice()["tone"] in prompt
        calls.append("editor")
        return {"title": TITLE, "paragraphs": [PARA], "bold_spans": ["Месси"],
                "voice": {"comment": POLL, "reason": "poll"}}, "mock"

    monkeypatch.setattr(vision, "generate_json", ocr)
    monkeypatch.setattr(write_copy, "generate_json", editor)
    for _ in range(2):
        assert inspect_photo.main() == write_copy.main() == write_voice.main() == place_emoji.main() == 0
    assert calls == ["ocr", "editor"]
    kind = read_json(folder / "photo-kind.json")
    assert kind["board_from_source"] and kind["visual"] == "infographic"
    assert read_json(folder / "story.json")["image_facts"]["facts"] == PANELS
    result = machine_check(folder, draft=True)
    assert result["status"] == "PASS", {k: v for k, v in result["checks"].items() if v["status"] == "FAIL"}
    text = result["caption"]["plain"]
    assert PARA in text and LEAD not in text and text.endswith(POLL)
    for model in flux.MODELS[1:]:
        prompt = art.infographic_prompt(kind, TITLE, model=model)
        assert "Каждая подпись строго на своём кадре" in prompt
        assert prompt.splitlines()[-2:] == PANELS and "Тонкая цельная рамка" not in prompt
    assert not vision.board_error(kind, BOARD)
    for wrong in (PANELS[::-1], [" ".join(PANELS)], PANELS[:1]):
        assert vision.board_error(kind, {**BOARD, "facts": wrong})

    copy = read_json(folder / "copy.json")
    write_json(folder / "copy.json", {**copy, "paragraphs": [PARA.replace("Месси ", "")]})
    assert machine_check(folder, draft=True)["checks"]["wording"]["status"] == "FAIL"
    write_json(folder / "copy.json", {**copy, "title": LEAD, "paragraphs": []})
    assert machine_check(folder, draft=True)["checks"]["wording"]["status"] == "FAIL"


@pytest.mark.parametrize("text", [TITLE, PARA, LEAD, TITLE + " Через пару часов после церемонии Месси сделал фото.",
                                  TITLE + " " + PARA.replace("Через пару часов", "Сразу"),
                                  TITLE + " " + PARA + " Так он ответил сопернику."])
def test_lost_panel_or_invented_cause(text):
    assert vision.picture_context_issue(BOARD, text)


def test_split_photo_and_social_caption_are_not_advertising(folder):
    assert vision.heuristic({"title": "Длинное сообщение " * 20}, folder / "photo.jpg")["check_context"]
    assert strip_ads(PARA + "\nНаши соцсети\nПодписывайтесь на канал") == PARA


@pytest.mark.parametrize("ambiguous", [True, False])
def test_unread_image_cannot_fall_back_to_the_teaser(folder, monkeypatch, ambiguous):
    data = ({"engine": "heuristic", "kind": "photo", "check_context": True, "news_in_image": False}
            if ambiguous else {**BOARD, "facts": PANELS[:1]})
    monkeypatch.setattr(inspect_photo, "analyze", lambda *_: data)
    assert inspect_photo.main() == 0
    assert "source-board.json" in copy_workflow.prepare_fallback(folder)
    assert not copy_workflow.recover_cursor_fallback(folder)
    write_json(folder / "source-board.json", {"subtype": "photo", "data_complete": True, "facts": [], "numbers": []})
    if not ambiguous:
        assert "source-board.json" in copy_workflow.prepare_fallback(folder)
        write_json(folder / "source-board.json", BOARD)
    write_json(folder / "copy.json", {"title": TITLE, "paragraphs": [PARA]})
    assert copy_workflow.prepare_fallback(folder) == ["voice.json"]  # заготовка не считается ответом
    assert read_json(folder / "story.json")["visual"] == ("photo" if ambiguous else "infographic")
    assert inspect_photo.main() == 0
    assert not read_json(folder / "photo-kind.json").get("needs_source_board")


@pytest.mark.parametrize("sensitive", ["Тренер ушёл из жизни", "Погибли болельщики", "Семья в трауре",
                                        "Тяжёлая травма защитника", "Игрок в реанимации", "Клуб выразил соболезнования",
                                        "Дело о домашнем насилии", "Минута молчания перед матчем"])
def test_even_image_only_tragedy_suppresses_all_comments(folder, sensitive):
    story = read_json(folder / "story.json")
    story["image_facts"] = {"facts": [sensitive]}
    write_json(folder / "story.json", story)
    write_json(folder / "voice.json", {"comment": POLL, "reason": "poll"})
    assert write_voice.main() == 0
    voice = read_json(folder / "voice.json")
    assert not voice["comment"] and voice["reason"] == "sensitive_story"


def test_main_voice_is_stable_configurable_and_independent_of_gap(folder, monkeypatch):
    assert channel.voice()["rate"] == 90 and channel.voice()["gap"] == 0
    eligible = sum(write_voice.selected({"url": f"https://t.me/sample/{i}"}, 90) for i in range(5000))
    assert 4350 < eligible < 4650
    story = read_json(folder / "story.json")
    assert write_voice.selected(story, 90) == write_voice.selected({**story, "title": "Другое"}, 90)
    monkeypatch.setattr(write_voice, "voice_config", lambda: {"tone": "Спокойный тон", "rate": 0, "gap": 0})
    assert write_voice.voice_context(folder, "STATUS: ready")[0] == "voice_rate"
    note = write_voice.voice_rules(channel.file("voice").read_text())
    assert "Спокойный тон" in note and "токсич" not in note
    for bad in (-1, 101, 0.8, True):
        with pytest.raises(ValueError, match="voice.rate"):
            validate({**channel_profile.template("football"), "voice": {"rate": bad}}, channel_profile.ROOT)


@pytest.mark.parametrize("comment", ["🤡 — По делу\n🤡 — Награду в музей", "👍 — Да\n👎 — да!",
                                    "⚡ — Повезло\nтекст без знака", "Вот вам\nи победа", "Как вам?", "я" * 111])
def test_skip_bad_reaction_without_stopping_news(comment):
    assert not write_voice.normalize({"comment": comment}, "mock")["comment"]


def test_single_render_reuses_verified_collage_and_checks_final_image(folder, monkeypatch):
    monkeypatch.setattr(inspect_photo, "analyze", lambda *_: dict(BOARD))
    assert inspect_photo.main() == 0
    write_json(folder / "copy.json", {"title": TITLE, "paragraphs": [PARA], "bold_spans": ["Месси"]})
    write_json(folder / "voice.json", {"comment": None})
    assert place_emoji.main() == 0
    draft = machine_check(folder, draft=True)
    assert draft["status"] == "PASS"
    write_json(folder / "caption.json", draft["caption"])
    write_json(folder / "text-approval.json", {"review_hash": draft_fingerprint(folder)})
    calls = []

    def render(src, reference, prompt, dest, side, model):
        assert reference == channel.reference_image("feature")
        assert prompt.splitlines()[-2:] == PANELS
        calls.append("render")
        Image.new("RGB", (side, side), "green").save(dest)
        return {"task_id": "mock", "model": model["id"]}

    def verify(path, *, source=False):
        assert not source and path.name == "designed.jpg"
        calls.append("verify")
        return {**BOARD, "badge": vision.label_for(BOARD), "headline": TITLE, "footer": channel.footer()}

    monkeypatch.setattr(compose_photo, "render_infographic", render)
    monkeypatch.setattr(compose_photo, "read_board", verify)
    assert compose_photo.compose(folder) == compose_photo.compose(folder) == 0
    assert calls == ["render", "verify"]
    assert read_json(folder / "design.json")["rows_ok"]


def test_one_caption_no_numbers_and_no_sarcasm_about_health(folder, monkeypatch):
    facts = ["Защитник перенёс операцию на колене"]
    monkeypatch.setattr(inspect_photo, "analyze", lambda *_: {**BOARD, "subtype": "captioned", "facts": facts})

    def editor(prompt, schema, **kw):
        assert facts[0] in prompt and "voice" not in schema["properties"]
        return {"title": facts[0], "paragraphs": []}, "mock"

    monkeypatch.setattr(write_copy, "generate_json", editor)
    assert inspect_photo.main() == write_copy.main() == write_voice.main() == 0
    assert read_json(folder / "voice.json")["reason"] == "sensitive_story"
    assert place_emoji.main() == 0
    write_json(folder / "voice.json", {"comment": POLL, "reason": "poll"})
    assert machine_check(folder, draft=True)["checks"]["comment"]["status"] == "FAIL"


def test_regular_fan_posts_can_follow_each_other_and_quip_stays_separate(folder, monkeypatch):
    story = read_json(folder / "story.json")
    story.update(title="За весь матч команда ни разу не попала в створ", summary="", post_text="")
    write_json(folder / "story.json", story)
    monkeypatch.setattr(write_voice, "_history", lambda _: [folder / "prior.json"])
    write_json(folder / "prior.json", {"comment": POLL, "reason": "poll"})
    comment = "🥱 — Мяч подержали. Ворота решили не беспокоить."
    monkeypatch.setattr(write_copy, "generate_json", lambda *_a, **_kw: (
        {"title": story["title"], "voice": {"comment": comment, "reason": "cheer"}}, "mock"))
    assert write_copy.main() == write_voice.main() == 0
    assert read_json(folder / "voice.json")["comment"] == comment
    assert "voice" not in read_json(folder / "copy.json")
