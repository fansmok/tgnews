import base64
import io
import sys
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw

from newsagent import flux, gemini, vision
from newsagent.art import BOARD_LAYOUT, build_prompt, card_facts, infographic_prompt
from newsagent.branding import badge_label, pick_template
from newsagent.checks import machine_check
from newsagent.lexicon import detect_action, load_lexicon, match_scores
from newsagent.runtime import read_json, write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import compose_photo
import inspect_photo
import review_photo
import write_copy


def board(**overrides):
    return {
        "facts": ["Клуб | Очки", "Милан | 47", "Рома | 42"],
        "numbers": ["47", "42"], "subtype": "standings", "news_in_image": True,
        "kind": "infographic", "data_complete": True,
        **overrides,
    }


@pytest.mark.parametrize("subtype", [s for s in BOARD_LAYOUT if s != "other"])
def test_prompt_tracks_layout_and_keeps_last_cell(subtype):
    kind = board(subtype=subtype, facts=[f"строка {i}" for i in range(24)],
                 numbers=list(map(str, range(130))), texts=[{"src": "Milan", "ru": "Милан"}])
    prompt = infographic_prompt(kind, "Матчи Серии А")
    assert BOARD_LAYOUT[subtype] in prompt
    assert "не переставляй блоки" in prompt
    assert prompt.splitlines()[-24:] == kind["facts"]
    # Единственный источник печатных данных — строки OCR, без второго списка цифр или словаря.
    assert "128, 129" not in prompt and "Milan → Милан" not in prompt
    assert f"Рубрика: {vision.label_for(kind)}" in prompt
    assert "GOL88.RU" in prompt and "#D4BA5B" in prompt
    assert "строка 23" in write_copy.image_note({}, kind)


def test_presentation_is_grounded_in_caption():
    copy = {"title": "Сделка закрыта", "paragraphs": ["Игрок перешёл за 35,5 млн евро"],
            "quote": {"text": "Играли неплохо", "author": "Тренер"}, "bold_spans": ["Игрок"]}
    facts = card_facts({}, copy)
    assert facts["amount"] == "35,5 млн евро" and not facts["stat_value"]
    assert "Играли неплохо" not in build_prompt({}, copy, "transfer", facts)
    assert "Играли неплохо" in build_prompt({}, copy, "quote", facts)
    assert "Играли" not in build_prompt({}, copy, "quote", {**facts, "quote": facts["quote"] * 20})
    story = {"title": "«Милан» ведёт переговоры о переходе вратаря за 35 млн евро", "action": "transfer"}
    assert pick_template(story, {}) == "main"
    assert badge_label(story, {}, "main") == "ИНТЕРЕС"
    stats = {"title": "Кейн установил рекорд клуба — 38 голов за сезон"}
    assert pick_template(stats, {}) == "stats"
    assert card_facts(stats, {})["stat_value"] == "38 голов"


def test_score_is_not_kickoff_time_formation_or_range():
    assert not match_scores("В 12:10 или в 21:00, схема 4-2-3-1, на 2–3 недели, сезон 2025-2026")
    assert detect_action("Состав на матч в 21:00") == "lineup"
    assert card_facts({}, {"title": "В 19:30 счёт был 2:1"})["score"] == "2 : 1"
    assert not card_facts({}, {"title": "Было 2:1, стало 2:2"})["score"]


def test_reading_order_names_units_and_completeness():
    assert not vision.board_error(board(), board())
    for bad in [
        board(facts=["Клуб | Очки", "Милан | 42", "Рома | 47"]),
        board(facts=["Клуб | Очки", "Интер | 47", "Рома | 42"]),
        board(facts=["Клуб | Очки", "Милан | 47%", "Рома | 42"]),
        board(numbers=["42", "47"]), board(data_complete=False), board(facts=[]),
    ]:
        assert vision.board_error(board(), bad)
    assert not vision.board_error(board(facts=["Семён | −2,5"]), board(facts=["Семен| -2.5"]))
    assert not vision.board_error(board(facts=["Семён | −2,5"], numbers=["−2,5"]),
                                  board(facts=["Семен| -2.5"], numbers=["-2.5"]))
    assert vision.board_error(board(facts=["Иванов | −2,5"], numbers=["−2,5"]),
                              board(facts=["Иванов | +2,5"], numbers=["+2,5"]))
    assert vision.board_error(board(facts=[], numbers=[]), board(facts=[], numbers=[]))
    assert not vision.board_error(board(facts=["Кейн"], numbers=[]), board(facts=["Кейн"], numbers=[]))
    split = ["Христос Мандас", "25 лет", "Стоимость на Transfermarkt", "€20 000 000", "Позиция", "Вратарь"]
    grouped = ["Христос Мандас", "25 лет", "Стоимость на Transfermarkt | €20 000 000", "Позиция | Вратарь"]
    assert not vision.board_error(board(facts=split, numbers=["25", "20 000 000"]),
                                  board(facts=grouped, numbers=["25", "20 000 000"]))
    swapped = ["Христос Мандас", "25 лет", "Позиция", "Вратарь", "Стоимость на Transfermarkt", "€20 000 000"]
    assert vision.board_error(board(facts=split, numbers=["25", "20 000 000"]),
                              board(facts=swapped, numbers=["25", "20 000 000"])) == "расхождение в строке 3"
    poster = ["53", "БАЛЛЫ ПО СИСТЕМЕ ГОЛ+ПАС ЗА 2026 ГОД", "53"]
    wrapped = ["53", "БАЛЛЫ ПО СИСТЕМЕ", "ГОЛ+ПАС ЗА 2026 ГОД", "53"]
    cover = {"headline": "Рафинья и Ламин Ямаль набрали по 53 очка за год",
             "badge": "СТАТИСТИКА", "footer": "GOL88.RU"}
    leaked = ["СТАТИСТИКА", cover["headline"], *poster, "GOL88.RU"]
    assert not vision.board_error(board(facts=poster, numbers=["53", "2026", "53"], subtype="stats"),
                                  board(facts=wrapped, numbers=["53", "2026", "53"], subtype="stats"))
    assert not vision.board_error(board(facts=wrapped, numbers=["53", "2026", "53"], subtype="stats"),
                                  board(facts=poster, numbers=["53", "2026", "53"], subtype="stats"))
    assert not vision.board_error(
        board(facts=poster, numbers=["53", "2026", "53"], subtype="stats"),
        board(facts=leaked, numbers=["53", "2026", "53"], subtype="stats", **cover),
        cover=cover,
    )
    assert vision.board_error(board(facts=poster, numbers=["53", "2026", "53"], subtype="stats"),
                              board(facts=poster[:2], numbers=["53", "2026"], subtype="stats")
                              ) == "не совпало число строк"
    assert vision.board_error(board(facts=["12", "3"], numbers=["12", "3"]),
                              board(facts=["123"], numbers=["123"])) == "числа или их порядок не совпали"


def _source(tmp_path):
    image = Image.new("RGB", (800, 900), "white")
    ImageDraw.Draw(image).rectangle((25, 30, 375, 755), fill="darkgreen")
    image.save(tmp_path / "photo.png")
    story = {"title": "Таблица Серии А", "visual": "infographic", "url": "https://t.me/table/1"}
    write_json(tmp_path / "photo.json", {"status": "ok", "file": "photo.png", "width": 800, "height": 900})
    write_json(tmp_path / "story.json", story)
    write_json(tmp_path / "copy.json", {"title": "У «Милана» 47 очков"})
    write_json(tmp_path / "photo-kind.json", board())


def test_vision_reclassifies_changed_source_and_keeps_all_names(tmp_path, monkeypatch):
    monkeypatch.delenv("KIE_API_KEY", raising=False)
    _source(tmp_path)
    rows = [f"Игрок {i}" for i in range(11)]
    assert vision.is_infographic(board(subtype="lineup", facts=rows))
    assert vision.heuristic({"title": "Стартовые составы", "summary": "Длинная подпись " * 40},
                            tmp_path / "photo.png")["worth_vision"]
    calls = []
    monkeypatch.setattr(inspect_photo, "analyze", lambda *_: calls.append(1) or board(subtype="lineup", facts=rows))
    monkeypatch.setattr(sys, "argv", ["inspect_photo", "--run-dir", str(tmp_path)])
    assert inspect_photo.main() == inspect_photo.main() == 0
    assert len(calls) == 1
    assert read_json(tmp_path / "story.json")["image_facts"]["facts"] == rows
    Image.new("RGB", (800, 900), "blue").save(tmp_path / "photo.png")
    assert inspect_photo.main() == 0 and len(calls) == 2


def test_prepare_fallback_recovers_source_board_from_kind(tmp_path):
    import hashlib

    from copy_workflow import prepare_fallback

    _source(tmp_path)
    story = read_json(tmp_path / "story.json")
    source_hash = hashlib.sha256((tmp_path / "photo.png").read_bytes()).hexdigest()
    write_json(
        tmp_path / "photo-kind.json",
        {
            **board(),
            "needs_source_board": True,
            "board_from_source": False,
            "source_hash": source_hash,
            "story_url": story["url"],
        },
    )
    missing = prepare_fallback(tmp_path)
    assert "source-board.json" not in missing
    assert not read_json(tmp_path / "photo-kind.json").get("needs_source_board")


def test_vision_down_auto_photo_board_skips_cursor(tmp_path):
    import hashlib

    from copy_workflow import prepare_fallback

    _source(tmp_path)
    story = read_json(tmp_path / "story.json")
    source_hash = hashlib.sha256((tmp_path / "photo.png").read_bytes()).hexdigest()
    write_json(
        tmp_path / "photo-kind.json",
        {
            "engine": "heuristic",
            "kind": "photo",
            "visual": "photo",
            "subtype": "other",
            "needs_source_board": True,
            "context_unverified": True,
            "gemini_vision_down": True,
            "source_hash": source_hash,
            "story_url": story["url"],
        },
    )
    assert "source-board.json" not in prepare_fallback(tmp_path)
    kind = read_json(tmp_path / "photo-kind.json")
    assert not kind.get("needs_source_board")


def test_recover_source_board_from_photo_kind_after_cursor(tmp_path):
    import hashlib

    from copy_workflow import prepare_fallback, recover_cursor_fallback

    _source(tmp_path)
    story = read_json(tmp_path / "story.json")
    source_hash = hashlib.sha256((tmp_path / "photo.png").read_bytes()).hexdigest()
    write_json(
        tmp_path / "photo-kind.json",
        {
            **board(),
            "needs_source_board": True,
            "board_from_source": False,
            "source_hash": source_hash,
            "story_url": story["url"],
        },
    )
    assert recover_cursor_fallback(tmp_path)
    assert not read_json(tmp_path / "photo-kind.json").get("needs_source_board")
    assert read_json(tmp_path / "story.json")["visual"] == "infographic"
    assert prepare_fallback(tmp_path) == []


def test_source_board_stub_prefills_kind_rows(tmp_path):
    import hashlib

    from copy_workflow import prepare_fallback

    _source(tmp_path)
    story = read_json(tmp_path / "story.json")
    source_hash = hashlib.sha256((tmp_path / "photo.png").read_bytes()).hexdigest()
    partial = board()["facts"][:2]
    write_json(
        tmp_path / "photo-kind.json",
        {
            **board(),
            "needs_source_board": True,
            "board_from_source": False,
            "data_complete": False,
            "facts": partial,
            "source_hash": source_hash,
            "story_url": story["url"],
        },
    )
    assert "source-board.json" in prepare_fallback(tmp_path)
    stub = read_json(tmp_path / "source-board.json")
    assert stub.get("_stub") and stub["facts"] == partial


def test_unreadable_board_is_never_downgraded_to_a_portrait(tmp_path, monkeypatch):
    _source(tmp_path)
    (tmp_path / "photo-kind.json").unlink()
    monkeypatch.setenv("KIE_API_KEY", "fake")
    monkeypatch.setattr(sys, "argv", ["inspect_photo", "--run-dir", str(tmp_path)])
    monkeypatch.setattr(inspect_photo, "analyze", lambda *_: board(data_complete=False, facts=[]))
    monkeypatch.setattr(
        inspect_photo,
        "read_board",
        lambda *args, **kwargs: (_ for _ in ()).throw(gemini.GeminiUnavailable("offline")),
    )
    assert inspect_photo.main() == 0
    assert read_json(tmp_path / "photo-kind.json")["needs_source_board"]
    from copy_workflow import prepare_fallback
    assert "source-board.json" in prepare_fallback(tmp_path)
    stub = read_json(tmp_path / "source-board.json")
    assert stub.get("_stub") is True and stub["subtype"] == "standings" and stub["facts"] == []
    assert "photo.png" in (tmp_path / "copy-brief.md").read_text()
    assert "source-board.json" in (tmp_path / "copy-brief.md").read_text()
    write_json(tmp_path / "source-board.json", board(numbers=["42", "47"]))
    assert "source-board.json" in prepare_fallback(tmp_path)
    write_json(tmp_path / "source-board.json", board())
    assert "source-board.json" not in prepare_fallback(tmp_path)
    restored = read_json(tmp_path / "photo-kind.json")
    assert restored["board_origin"] == "cursor" and restored["facts"] == board()["facts"]
    assert restored["visual"] == "infographic" and restored["board_from_source"]
    assert read_json(tmp_path / "story.json")["image_facts"]["facts"] == board()["facts"]
    assert not (tmp_path / "kie-job.json").exists()


def _final_board(**changes):
    return {**board(), "badge": "ТАБЛИЦА", "headline": "У «Милана» 47 очков", "footer": "GOL88.RU", **changes}


@pytest.mark.parametrize("changes", [{}, {"headline": "У «Милана» 48 очков"}, {"badge": "ИТОГИ"},
                                     {"footer": "GOL8.RU"}, {"footer": ""}, {"numbers": ["47", "42", "88"]}])
def test_full_card_ocr_separates_editorial_text_without_assuming_a_crop(tmp_path, monkeypatch, changes):
    _source(tmp_path)
    monkeypatch.setenv("KIE_API_KEY", "fake")
    calls = []

    def generate(prompt, schema, **kwargs):
        calls.append(schema)
        assert "GOL88.RU" not in prompt and "Милана" not in prompt
        if schema == vision.BOARD_SCHEMA:
            return board(), "test"
        assert {"badge", "headline", "footer"} <= set(schema["required"])
        raw = base64.b64decode(kwargs["images"][0]["inline_data"]["data"])
        assert raw == (tmp_path / "designed.jpg").read_bytes()
        return _final_board(**changes), "test"

    def render(photo, reference, prompt, dest, side, model):
        with Image.open(photo) as image:
            image.resize((side, side)).save(dest)
        return {"model": "test", "task_id": "id"}

    monkeypatch.setattr(vision, "generate_json", generate)
    monkeypatch.setattr(compose_photo, "render_infographic", render)
    assert compose_photo.compose(tmp_path) == compose_photo.compose(tmp_path) == int(bool(changes))
    assert calls == [vision.BOARD_SCHEMA, vision.COVER_SCHEMA]
    design = read_json(tmp_path / "design.json")
    assert "slots" not in design
    assert (tmp_path / "designed.jpg").exists() == (not changes)
    if changes:
        assert "не совп" in design["flux_error"]
    else:
        assert design["rows_ok"] and design["numbers_after"] == ["47", "42"]


def test_compose_always_reads_source_board_after_inspect(tmp_path, monkeypatch):
    _source(tmp_path)
    write_json(tmp_path / "photo-kind.json", board(data_complete=False, facts=[]))
    monkeypatch.setenv("KIE_API_KEY", "fake")
    source_reads = []

    def read_board(path, *, source=False):
        if source:
            source_reads.append(1)
            return board()
        return _final_board()

    def render(photo, reference, prompt, dest, side, model):
        with Image.open(photo) as image:
            image.resize((side, side)).save(dest)
        return {"model": "test", "task_id": "id"}

    monkeypatch.setattr(compose_photo, "render_infographic", render)
    monkeypatch.setattr(compose_photo, "read_board", read_board)
    monkeypatch.setattr(sys, "argv", ["compose", "--run-dir", str(tmp_path)])
    assert compose_photo.main() == 0
    assert source_reads == [1]
    assert read_json(tmp_path / "photo-kind.json")["board_from_source"] is True


@pytest.mark.parametrize("case", ["ok", "swapped", "no_ocr", "credits", "unreadable"])
def test_card_verification_fallback_and_reuse(tmp_path, monkeypatch, case):
    _source(tmp_path)
    monkeypatch.setenv("KIE_API_KEY", "fake")
    if case == "unreadable":
        write_json(tmp_path / "photo-kind.json", board(data_complete=False))
    calls = []

    def render(photo, reference, prompt, dest, side, model):
        calls.append(1)
        if case == "credits":
            raise flux.FluxUnavailable("no credits")
        with Image.open(photo) as image:
            image.resize((side, side)).save(dest)
        return {"model": "test", "task_id": "id"}

    def verify(path, *, source=False):
        if case == "no_ocr" and not source:
            raise gemini.GeminiUnavailable("offline")
        if case == "unreadable" and source:
            return board(data_complete=False)
        if case == "swapped" and not source:
            return board(facts=["Клуб | Очки", "Рома | 47", "Милан | 42"])
        return board() if source else _final_board()

    monkeypatch.setattr(compose_photo, "render_infographic", render)
    monkeypatch.setattr(compose_photo, "read_board", verify)
    monkeypatch.setattr(sys, "argv", ["compose", "--run-dir", str(tmp_path), "--force"])
    expected = 0 if case in {"ok", "credits"} else 1
    assert compose_photo.main() == compose_photo.main() == expected
    assert len(calls) == (0 if case == "unreadable" else 1)
    design = read_json(tmp_path / "design.json")
    if case == "ok":
        assert design["rows_ok"] and design["width"] == 1080
        assert "Рома | 42" in (tmp_path / "design-prompt.txt").read_text()
        assert review_photo.review(tmp_path)["verdict"] == "PASS"
    elif case == "credits":
        assert (tmp_path / "designed.jpg").read_bytes() == (tmp_path / "photo.png").read_bytes()
        for name, value in {"photo-review": review_photo.review(tmp_path), "voice": {},
                            "emoji": {"title_emoji": {"set_name": "unicode_fallback", "fallback": "⚽"}},
                            "slot-plan": {"publish_at": "2026-12-10T13:00:00+03:00"}, "memory-decision": {}}.items():
            write_json(tmp_path / f"{name}.json", value)
        assert machine_check(tmp_path)["checks"]["design"]["status"] == "PASS"
        Image.new("RGB", (800, 900), "orange").save(tmp_path / "designed.jpg")
        assert machine_check(tmp_path)["checks"]["design"]["status"] == "FAIL"
    else:
        assert not (tmp_path / "designed.jpg").exists()


def test_kie_status_retry_does_not_create_new_task(tmp_path, monkeypatch):
    _source(tmp_path)
    buffer = io.BytesIO()
    Image.new("RGB", (1024, 1024), "white").save(buffer, "JPEG")
    responses = iter([httpx.ReadTimeout("timeout"),
                      {"code": 200, "data": {"state": "success", "resultJson": {"resultUrls": ["https://example.test/1"]}}},
                      buffer.getvalue()])

    def get(url, **kwargs):
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        params = {"json": response} if isinstance(response, dict) else {"content": response}
        return httpx.Response(200, request=httpx.Request("GET", url), **params)

    created = []
    monkeypatch.setattr(flux, "_auth", lambda: {})
    monkeypatch.setattr(flux, "_create_task", lambda *a, **k: created.append(1) or "task")
    monkeypatch.setattr(flux, "upload_image", lambda *_: "https://example.test/photo")
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(flux.time, "sleep", lambda _: None)
    card = tmp_path / "designed.jpg"
    flux.render_card(tmp_path / "photo.png", None, "test", card)
    assert Image.open(card).size == (600, 600) and created == [1]
    write_json(tmp_path / "design.json", {"file": "designed.jpg", "width": 600, "height": 600})
    assert review_photo.review(tmp_path)["verdict"] == "REWORK"
    (tmp_path / "kie-job.json").write_text("{")
    with pytest.raises(flux.FluxUnavailable):
        flux.render_card(tmp_path / "photo.png", None, "test", card)
    assert created == [1]


def test_prefix_currency_and_declined_deal():
    assert card_facts({}, {"title": "Сделка на €42,5 млн"})["amount"] == "€42,5 млн"
    assert pick_template({"title": "Клуб не купит игрока за 35 млн евро", "action": "transfer"}, {}) == "main"


def test_inspect_reuses_classify_rows_when_source_ocr_unavailable(tmp_path, monkeypatch):
    _source(tmp_path)
    monkeypatch.setenv("KIE_API_KEY", "fake")
    classified = board()

    def read(path, *, source=False):
        if source:
            raise gemini.GeminiUnavailable("cached down")
        return _final_board()

    monkeypatch.setattr(inspect_photo, "analyze", lambda *_: classified)
    monkeypatch.setattr(inspect_photo, "read_board", read)
    monkeypatch.setattr(sys, "argv", ["inspect_photo", "--run-dir", str(tmp_path)])
    assert inspect_photo.main() == 0
    kind = read_json(tmp_path / "photo-kind.json")
    assert kind["board_from_source"] and kind["facts"] == classified["facts"]


def test_one_set_of_source_rows_for_copy_generation_and_review(tmp_path, monkeypatch):
    _source(tmp_path)
    monkeypatch.setenv("KIE_API_KEY", "fake")
    monkeypatch.setattr(sys, "argv", ["inspect_photo", "--run-dir", str(tmp_path)])
    calls = []

    def inspect(*args):
        calls.append("classify")
        return board(facts=["Милан | 40"], numbers=["40"])

    def read(path, *, source=False):
        calls.append(path.name)
        return board() if source else _final_board()

    def render(photo, reference, prompt, dest, side, model):
        calls.append("render")
        assert "Милан | 47" in prompt and "Милан | 40" not in prompt
        with Image.open(photo) as image:
            image.resize((side, side)).save(dest)
        return {"model": "test", "task_id": "id"}

    monkeypatch.setattr(inspect_photo, "analyze", inspect)
    monkeypatch.setattr(inspect_photo, "read_board", read)
    monkeypatch.setattr(compose_photo, "read_board", read)
    monkeypatch.setattr(compose_photo, "render_infographic", render)
    assert inspect_photo.main() == inspect_photo.main() == 0
    story, kind = read_json(tmp_path / "story.json"), read_json(tmp_path / "photo-kind.json")
    assert story["image_facts"]["facts"] == kind["facts"] == board()["facts"]
    assert "Милан | 47" in write_copy.image_note(story, kind)
    assert compose_photo.compose(tmp_path) == compose_photo.compose(tmp_path) == 0
    assert calls == ["classify", "photo.png", "render", "designed.jpg"]


@pytest.mark.parametrize("wrong", [{"story_url": "https://t.me/other/2"}, {"sha256": "unrelated"}])
def test_source_mixup_stops_before_vision_or_kie(tmp_path, monkeypatch, wrong):
    _source(tmp_path)
    write_json(tmp_path / "photo.json", {"status": "ok", "file": "photo.png", **wrong})
    monkeypatch.setattr(sys, "argv", ["inspect_photo", "--run-dir", str(tmp_path)])
    monkeypatch.setattr(inspect_photo, "analyze", lambda *args: pytest.fail("wrong source"))
    monkeypatch.setattr(compose_photo, "read_board", lambda *args, **kw: pytest.fail("wrong source"))
    monkeypatch.setenv("KIE_API_KEY", "fake")
    assert inspect_photo.main() == compose_photo.compose(tmp_path) == 1
    assert not (tmp_path / "kie-job.json").exists()


@pytest.mark.parametrize("payment,expected", [
    ("Заплатили 1 200 000 евро.", "1 200 000 евро"),
    ("Заплатили €12,5 млн.", "€12,5 млн"),
    ("Цена — 15–20 млн евро.", ""),
    ("Цена — €15–20 млн.", ""),
    ("Цена — 5 млн + 2 млн евро.", ""),
    ("Заплатят примерно 20 млн евро.", ""),
    ("Игрок стоил около 12 млн евро.", ""),
])
def test_exact_price_only(payment, expected):
    assert card_facts({}, {"title": "Переход", "paragraphs": [payment]})["amount"] == expected


@pytest.mark.parametrize("context", [
    "Серия пенальти решила исход. За 120 минут сыграли 1:1.",
    "Первый матч закончился 2:0.", "К перерыву было 0:1.", "Победа по сумме двух встреч — 3:2.",
])
def test_partial_scores_are_not_a_final_score_plaque(context):
    post = {"title": "«Север» победил в дерби", "paragraphs": [context]}
    facts = card_facts({}, post)
    assert not facts["score"] and "Выноска:" not in build_prompt({}, post, "result", facts)


@pytest.mark.parametrize("title,body,expected", [
    ("Волков перешёл в «Север»", "Игрок перешёл на правах аренды с правом выкупа.", "АРЕНДА"),
    ("«Север» выкупил защитника после аренды", "", "ТРАНСФЕР"),
    ("«Север» не выкупил защитника", "", "СИТУАЦИЯ"),
    ("Вратарь не получил серьёзной травмы", "", "СИТУАЦИЯ"),
])
def test_badge_tracks_actual_event(title, body, expected):
    story = {"title": title, "action": detect_action(title)}
    copy = {"title": title, "paragraphs": [body]}
    assert badge_label(story, copy, pick_template(story, copy)) == expected


def test_long_headlines_and_multiple_scores_keep_their_context():
    title = "Волков вернулся к тренировкам с основной командой после двух месяцев восстановления"
    prompt = build_prompt({}, {"title": title}, "main", {}, source_size=(720, 1280))
    assert prompt.count(title) == 1 and "всю доступную ширину" in prompt
    title = "После 1:1 «Север» победил по пенальти 4:2"
    prompt = build_prompt({}, {"title": title}, "result", {"score": "4 : 2"})
    assert prompt.count(title) == 1 and "без отдельного табло" in prompt and "Выноска:" not in prompt


def test_missing_board_assignment_stops_before_kie(tmp_path, monkeypatch):
    _source(tmp_path)
    write_json(tmp_path / "photo-kind.json", board(board_from_source=True))
    monkeypatch.setattr(compose_photo, "cover_plan", lambda *args: {"headline": "Таблица"})
    monkeypatch.setattr(compose_photo, "render_infographic", lambda *a, **kw: pytest.fail("paid before layout"))
    assert compose_photo.compose(tmp_path) == 1
    assert "неполное задание" in read_json(tmp_path / "design.json")["flux_error"]
    assert not (tmp_path / "kie-job.json").exists()


def test_only_intact_player_fields_can_move():
    header = ["Христос Мандас", "25 лет"]
    price = ["Стоимость на Transfermarkt", "€20 000 000"]
    position = ["Позиция", "Вратарь"]
    before = board(subtype="market", facts=header + price + position, numbers=["25", "20 000 000"])
    swapped = {**before, "facts": header + ["Позиция | Вратарь", *price]}
    assert vision.player_fields_reordered(before, swapped)
    assert not vision.board_error(before, swapped)
    assert not vision.board_error(swapped, before)
    for subtype in ("standings", "comparison", "ranking", "list", "timeline", "lineup", "bracket"):
        assert vision.board_error({**before, "subtype": subtype}, swapped)
    for rows in (
        ["Другой игрок", "25 лет", *position, *price], header + position + [price[0], "$20 000 000"],
        header + position + [price[0], "€2 000 000"], header + ["Позиция", "Защитник", *price],
        header + [position[0], price[1], price[0], position[1]], header + position + position,
        header + position + price + position, header + position, header + ["Позиция | Вратарь | " + price[0], price[1]],
    ):
        assert vision.board_error(before, {**swapped, "facts": rows})
    assert vision.board_error(before, {**swapped, "numbers": ["20 000 000", "25"]})
    assert vision.board_error(before, {**swapped, "data_complete": False})
    assert vision.board_error(before, swapped, cover={"headline": "Мандас", "badge": "СТОИМОСТЬ", "footer": "GOL88.RU"})
