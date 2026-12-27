"""Обложки от двух генераторов. Сетевые вызовы заменены локальными тестовыми данными."""
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from newsagent import art, flux, vision
from newsagent.branding import badge_label, brand_spec, pick_template
from newsagent.card_layout import check_layout, copy_key, plan_grid, plan_layout, render_layout
from newsagent.channel import footer, reference_image
from newsagent.runtime import read_json, repo_root, write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import compose_photo
import review_photo


@pytest.mark.parametrize(("action", "title", "expected"), [
    ("transfer", "Нападающий может перейти в другой клуб за 50 млн евро", "ПЕРСПЕКТИВЫ"),
    ("transfer", "Клуб ведёт переговоры о переходе за 30 млн евро", "ИНТЕРЕС"),
    ("transfer", "Клуб предложил 50 млн евро за вратаря", "ПРЕДЛОЖЕНИЕ"),
    ("transfer", "Клуб опроверг переход за 30 млн евро", "ОПРОВЕРЖЕНИЕ"),
    ("transfer", "Защитник отказался от перехода", "ОТКАЗ"),
    ("transfer", "Защитник не перейдёт в другой клуб", "СИТУАЦИЯ"),
    ("transfer", "Неофициально игрок перейдёт летом", "СЛУХ"),
    ("transfer", "Клуб арендовал полузащитника", "АРЕНДА"),
    ("transfer", "Полузащитник вернулся из аренды", "ВОЗВРАЩЕНИЕ"),
    ("transfer", "Полузащитник продлил контракт на год", "КОНТРАКТ"),
    ("transfer", "Рыночная стоимость защитника выросла до 18 млн евро", "СТОИМОСТЬ"),
    ("transfer", "Клуб купил защитника за 18 млн евро", "ТРАНСФЕР"),
    ("injury", "Вратарь восстановился после травмы", "ВОЗВРАЩЕНИЕ"),
    ("injury", "Вратарь избежал серьёзной травмы", "СИТУАЦИЯ"),
    ("sack", "Тренера могут уволить в конце сезона", "ПЕРСПЕКТИВЫ"),
    ("sack", "Тренер не уволен", "СИТУАЦИЯ"),
    ("sack", "Тренер отправлен в отставку", "ОТСТАВКА"),
    ("lineup", "Назван стартовый состав", "СОСТАВ"),
    ("news", "Капитан дисквалифицирован на три матча", "ДИСКВАЛИФИКАЦИЯ"),
    ("news", "Капитан побил рекорд за 12 матчей", "РЕКОРД"),
])
def test_editorial_badges(action, title, expected):
    story = {"action": action, "title": title}
    template = pick_template(story, {})
    label = badge_label(story, {}, template)
    assert label == expected
    plan = plan_layout(template, label, title, art.card_facts(story, {}))
    assert plan["type"]["badge"]["lines"] == [expected]
    assert plan["type"]["footer"]["lines"] == [footer()]
    assert " ".join(plan["type"]["headline"]["lines"]) == title
    for name, block in plan["type"].items():
        face = ImageFont.truetype(str(repo_root() / brand_spec()["fonts"][block["font"]]), block["size"] * 2)
        for line in block["lines"]:
            bbox = face.getbbox(line)
            assert bbox[2] - bbox[0] <= 2 * plan["slots"][name][2]


def test_badges_do_not_match_unrelated_substrings():
    for text in ["Тренер признал ошибку", "Он провёл интересный матч", "Клуб восстановил справедливость"]:
        assert badge_label({"title": text}, {}, "main") not in {"НАГРАДА", "ИНТЕРЕС", "ВОЗВРАЩЕНИЕ"}


def _source(run, title, action, size=(1280, 720)):
    Image.new("RGB", size, "green").save(run / "source.jpg")
    write_json(run / "photo.json", {"status": "ok", "file": "source.jpg", "width": size[0], "height": size[1]})
    write_json(run / "story.json", {"url": "https://t.me/test/2", "title": title, "action": action})
    write_json(run / "copy.json", {"title": title, "paragraphs": ["Клуб сообщил об этом сегодня."]})


def _field(dest):
    # Линии поля служат маркерами сохранности верхней части кадра.
    im = Image.new("RGB", (600, 600), "#174d31")
    draw = ImageDraw.Draw(im)
    for x in range(0, 600, 120):
        draw.rectangle((x, 0, x + 60, 600), fill="#185937")
    draw.line((300, 0, 300, 600), fill="#c5dccf", width=2)
    draw.ellipse((208, 78, 392, 262), outline="#c5dccf", width=2)
    draw.ellipse((295, 165, 305, 175), fill="#c5dccf")
    draw.rectangle((-1, 88, 65, 252), outline="#c5dccf", width=2)
    draw.rectangle((535, 88, 601, 252), outline="#c5dccf", width=2)
    im.save(dest, quality=97)


@pytest.mark.parametrize("model,profile", [("ChatGPT Images", "gpt-image"), ("NanoBanan", "nano-banana"),
                                            ("nano-banana-3", "nano-banana")])
def test_final_ai_card_is_never_overpainted_or_regenerated(tmp_path, monkeypatch, model, profile):
    title = "«Север» обыграл «Юг» со счётом 2:1"
    _source(tmp_path, title, "result")
    monkeypatch.setenv("KIE_MODEL", model)
    monkeypatch.delenv("KIE_MODELS", raising=False)
    calls = []

    def render(photo, reference, prompt, dest, *, model):
        assert reference == reference_image("pace") and photo.name == "source.jpg"
        assert prompt.count(title) == prompt.count(footer()) == 1 and "Широкий кадр" in prompt
        assert ("Преврати Image 2" in prompt) == (profile == "gpt-image")
        assert "табло" in prompt and "Рубрика: РЕЗУЛЬТАТ" in prompt
        assert art.prompt_profile(model) == profile
        assert dest.name == "designed.jpg"
        _field(dest)
        calls.append(dest.read_bytes())
        return {"model": model["id"], "task_id": "one"}

    monkeypatch.setattr(compose_photo, "render_card", render)
    assert compose_photo.compose(tmp_path, refresh_only=True) == 1
    assert compose_photo.compose(tmp_path) == 0
    first = read_json(tmp_path / "design.json")
    assert first["reference_style"] == "pace"
    assert first["prompt_profile"] == profile and first["render_mode"] == "full_ai"
    assert first["headline"] == title and first["detail"] == "" and "slots" not in first
    assert not (tmp_path / "design-base.jpg").exists()
    assert review_photo.review(tmp_path)["verdict"] == "PASS"
    assert compose_photo.compose(tmp_path) == 0
    copy = {"title": title, "paragraphs": ["Победу принёс гол в конце встречи."]}
    write_json(tmp_path / "copy.json", copy)
    assert compose_photo.compose(tmp_path, refresh_only=True) == 0
    updated = read_json(tmp_path / "design.json")
    assert updated["copy_key"] == copy_key(copy) != first["copy_key"]
    assert first["card_hash"] == updated["card_hash"]
    write_json(tmp_path / "copy.json", {"title": "Другой заголовок"})
    assert compose_photo.compose(tmp_path, refresh_only=True) == compose_photo.compose(tmp_path) == 1
    assert calls == [(tmp_path / "designed.jpg").read_bytes()]
    assert read_json(tmp_path / "design.json") == updated
    write_json(tmp_path / "copy.json", copy)
    (tmp_path / "designed.jpg").write_bytes(b"changed")
    assert compose_photo.compose(tmp_path) == 1 and len(calls) == 1


def _table():
    return {"kind": "infographic", "data_complete": True, "news_in_image": True, "subtype": "standings",
            "plain_grid": True, "facts": ["Команда | И | В | Н | П | Очки", "Север | 5 | 4 | 1 | 0 | 13",
                                          "Восток | 5 | 3 | 2 | 0 | 11", "Запад | 5 | 2 | 1 | 2 | 7",
                                          "Юг | 5 | 1 | 0 | 4 | 3"],
            "numbers": ["5", "4", "1", "0", "13", "5", "3", "2", "0", "11",
                        "5", "2", "1", "2", "7", "5", "1", "0", "4", "3"]}


@pytest.mark.parametrize("grid", [True, False])
def test_full_board_verifies_all_rows_and_preserves_data(tmp_path, monkeypatch, grid):
    title = "«Север» лидирует после пяти туров"
    _source(tmp_path, title, "news")
    data = {**_table(), "plain_grid": grid}
    write_json(tmp_path / "photo-kind.json", data)
    calls = []

    def render(photo, reference, prompt, dest, side, model):
        assert reference == reference_image("tactics")
        assert side == 1080 and prompt.splitlines()[-len(data["facts"]):] == data["facts"]
        assert title in prompt and footer() in prompt and "Рубрика: ТАБЛИЦА" in prompt
        assert "наложены отдельно" not in prompt and dest.name == "designed.jpg"
        calls.append("render")
        im = Image.new("RGB", (side, side), "#0b2419")
        draw = ImageDraw.Draw(im)
        draw.polygon([(0, 0), (0, 720), (640, 0)], fill="#204939")
        im.save(dest)
        calls.append(dest.read_bytes())
        return {"task_id": "table", "model": model["id"]}

    monkeypatch.setenv("KIE_API_KEY", "fake")

    def verify(path, *, source=False):
        if source:
            assert path.name == "source.jpg"
            calls.append("source")
            return data
        assert path.name == "designed.jpg"
        calls.append("read")
        return {**data, "badge": "ТАБЛИЦА", "headline": title, "footer": footer()}

    monkeypatch.setattr(compose_photo, "read_board", verify)
    monkeypatch.setattr(compose_photo, "render_infographic", render)
    assert compose_photo.compose(tmp_path) == 0
    before = read_json(tmp_path / "design.json")
    assert before["rows_ok"] and before["numbers_ok"]
    assert "grid" not in before and before["render_mode"] == "full_ai"
    write_json(tmp_path / "copy.json", {"title": title, "paragraphs": ["У «Севера» 13 очков."]})
    assert compose_photo.compose(tmp_path, refresh_only=True) == 0
    after = read_json(tmp_path / "design.json")
    assert after["rows_hash"] == before["rows_hash"] and after["card_hash"] == before["card_hash"]
    assert review_photo.review(tmp_path)["verdict"] == "PASS"
    write_json(tmp_path / "copy.json", {"title": "Новый заголовок"})
    assert compose_photo.compose(tmp_path, refresh_only=True) == 1
    write_json(tmp_path / "copy.json", {"title": title})
    write_json(tmp_path / "photo-kind.json", {**data, "board_from_source": True, "facts": data["facts"][:-1]})
    assert compose_photo.compose(tmp_path) == 1
    assert calls == ["source", "render", (tmp_path / "designed.jpg").read_bytes(), "read"]


@pytest.mark.parametrize("subtype", art.BOARD_LAYOUT)
def test_both_models_receive_all_structural_data_once(subtype):
    rows = [f"Строка {i} | −{i},5 % | 0" for i in range(25)]
    data = {**_table(), "subtype": subtype, "facts": rows, "plain_grid": False}
    header = "Распределение показателей"
    layout = plan_layout("infographic", vision.label_for(data), header, {})
    assert plan_grid(data, layout) is None
    prompts = [art.infographic_prompt(data, header, model=m, layout=layout) for m in flux.MODELS[1:]]
    assert prompts[0] != prompts[1]
    for prompt in prompts:
        assert "78%" not in prompt and art.BOARD_LAYOUT[subtype] in prompt
        assert "Без внешней рамки" in prompt and "цельная рамка" not in prompt
        assert prompt.splitlines()[-len(rows):] == rows
        assert prompt.count(rows[-1]) == 1 and header in prompt and footer() in prompt
        assert "Плотная сетка" in prompt


def test_unsafe_grid_and_ambiguous_cells_do_not_get_typeset():
    layout = plan_layout("infographic", "ГРУППЫ", "Группы турнира", {})
    for changes in [{"subtype": "groups"}, {"subtype": "map"}, {"plain_grid": False},
                    {"facts": ["a | b", "a |   "]}, {"facts": ["a | b", "one"]},
                    {"facts": ["a | b", "a | " + "ш" * 80]}]:
        assert plan_grid({**_table(), **changes}, layout) is None
    with pytest.raises(ValueError):
        art.infographic_prompt({"facts": ["a\nb"]}, "Итоги", layout=layout)


def test_typography_rejects_empty_base_overlaps_and_unbreakable_title(tmp_path):
    with pytest.raises(ValueError):
        plan_layout("main", "ФАКТ", "Ш" * 80, {})
    layout = plan_layout("main", "ФАКТ", "На стадионе откроют новую трибуну", {})
    Image.new("RGB", (600, 600), "white").save(tmp_path / "blank.jpg")
    with pytest.raises(ValueError, match="пустая"):
        render_layout(tmp_path / "blank.jpg", tmp_path / "out.jpg", layout)
    layout["slots"]["badge"] = layout["slots"]["footer"]
    with pytest.raises(ValueError, match="перекрытие"):
        check_layout(layout)


def test_short_attributed_quote_only_and_keep_a_single_amount():
    quote = {"quote": "Мы верили в победу", "attribution": "Капитан"}
    assert "detail" in plan_layout("quote", "ЦИТАТА", "Реакция на матч", quote)["type"]
    assert "detail" not in plan_layout("quote", "ЦИТАТА", "Реакция на матч", {**quote, "attribution": ""})["type"]
    assert "detail" not in plan_layout("quote", "ЦИТАТА", "«Мы верили в победу»", quote)["type"]
    title = "Клуб купил форварда за 12,5 млн евро"
    blocks = plan_layout("transfer", "ТРАНСФЕР", title, {"amount": "12,5 млн евро"})["type"]
    assert "detail" not in blocks and any("12,5 млн евро" in line for line in blocks["headline"]["lines"])
    assert not art.card_facts({}, {"title": "Зарплата в новом клубе — 12,5 млн евро"})["amount"]


@pytest.mark.parametrize("template", art.PHOTO_LAYOUT)
def test_scene_fit_and_manual_prompts(template):
    title = "Главная игра сезона"
    copy = {"title": title}
    layout = plan_layout(template, badge_label({}, copy, template), title, {})
    for spec in flux.MODELS[1:]:
        manual = art.build_prompt({}, copy, template, {}, model=spec, source_size=(600, 900))
        assert footer() in manual and title in manual and "Вертикальный кадр" in manual
        prompt = art.build_prompt({}, copy, template, {}, model=spec, layout=layout, source_size=(600, 900))
        assert art.PHOTO_LAYOUT[template] in prompt and "Вертикальный кадр" in prompt
        assert "Image 1" in prompt and "Image 2" in prompt
        assert title in prompt and footer() in prompt and manual == prompt
        assert "Рубрика: " in prompt and "финальный файл" in prompt
        assert len(prompt) < 2500


def test_unconfirmed_source_not_promoted_by_copy():
    story = {"action": "transfer", "title": "Клуб может купить форварда за 25 млн евро"}
    copy = {"title": "Клуб купит форварда за 25 млн евро"}
    template = pick_template(story, copy)
    assert template == "main"
    assert badge_label(story, copy, template) == "ПЕРСПЕКТИВЫ"


def test_sparse_poster_has_no_invented_face_or_social_interface():
    plan = plan_layout("quote", "ЦИТАТА", "Тренер о матче", {})
    text = art.build_prompt({}, {"title": "Тренер о матче"}, "quote", {}, model=flux.MODELS[2], layout=plan, kind={"kind": "screenshot"})
    assert "Убери интерфейс" in text and "Не выдумывай героя" in text


def test_copy_revalidation_precedes_machine_check(tmp_path, monkeypatch):
    import pipeline
    from newsagent.checks import machine_check

    _source(tmp_path, "Тренер продлил контракт", "contract")

    def render(photo, reference, prompt, dest, *, model):
        _field(dest)
        return {"model": model["id"], "task_id": "one"}

    monkeypatch.setattr(compose_photo, "render_card", render)
    assert compose_photo.compose(tmp_path) == 0
    for name, value in {"photo-review": review_photo.review(tmp_path), "voice": {},
                        "emoji": {"title_emoji": {"set_name": "unicode_fallback", "fallback": "⚽"}},
                        "slot-plan": {"publish_at": "2026-12-10T13:00:00+03:00"}, "memory-decision": {}}.items():
        write_json(tmp_path / f"{name}.json", value)
    assert machine_check(tmp_path)["checks"]["design"]["status"] == "PASS"
    write_json(tmp_path / "copy.json", {"title": "Тренер продлил контракт", "paragraphs": ["Срок соглашения — два года."]})
    assert machine_check(tmp_path)["checks"]["design"]["status"] == "FAIL"
    old_run = pipeline.run
    calls = []

    def run(script, *args):
        calls.append(script)
        if script == "compose_photo.py":
            assert "--refresh-text" in args
        return old_run(script, *args)

    monkeypatch.setattr(pipeline, "run", run)
    pipeline.summary(tmp_path, {"problems": []}, None)
    assert calls == ["compose_photo.py", "review_photo.py", "validate_post.py"]
    assert machine_check(tmp_path)["checks"]["design"]["status"] == "PASS"
    image = tmp_path / "designed.jpg"
    image.write_bytes(image.read_bytes() + b"changed")
    assert review_photo.review(tmp_path)["verdict"] == "REWORK"
    assert machine_check(tmp_path)["checks"]["design"]["status"] == "FAIL"
    assert compose_photo.compose(tmp_path) == 1


def test_pending_task_for_a_different_style_is_never_paid_twice(tmp_path, monkeypatch):
    source, ref = tmp_path / "source.jpg", tmp_path / "board.jpg"
    source.write_bytes(b"photo")
    ref.write_bytes(b"style1")
    key = flux._input_key(source, "background", flux.MODELS[2], 600, ref)
    write_json(tmp_path / "kie-job.json", {"status": "pending", "task_id": "one", "input_key": key})
    ref.write_bytes(b"style2")
    monkeypatch.setattr(flux, "_create_task", lambda *a, **k: pytest.fail("second task"))
    monkeypatch.setattr(flux, "_wait", lambda *a, **k: pytest.fail("wrong job"))
    with pytest.raises(ValueError, match="layout"):
        flux.render_card(source, ref, "background", tmp_path / "design-base.jpg", model=flux.MODELS[2])


def test_plain_grid_21_rows_fit_in_one_card():
    data = {**_table(), "facts": ["Место | Команда | Матчи | Очки"] +
            [f"{i} | Команда {i} | 20 | {50 - i}" for i in range(1, 21)]}
    plan = plan_layout("infographic", "ТАБЛИЦА", "Положение команд после двадцатого тура", {})
    grid = plan_grid(data, plan)
    assert grid["size"] >= 22 and grid["rows"][-1] == ["20", "Команда 20", "20", "30"]
    assert grid["step"] * len(grid["rows"]) < plan["slots"]["board"][3]
    assert all(a + w + 20 <= b for a, b, w in zip(grid["x"], grid["x"][1:], grid["widths"]))


@pytest.mark.parametrize("title", ["Тепловая карта игрока", "Карта ударов", "График стоимости футболистов",
                                    "Корзины жеребьёвки", "Заявка на турнир", "Хронология матча"])
def test_short_structural_caption_reaches_vision(title):
    assert vision.STRUCTURAL_CUES.search(title)


def test_no_russian_auto_correction_when_verifying_generated_cells(tmp_path, monkeypatch):
    file = tmp_path / "result.jpg"
    _field(file)
    calls = []
    monkeypatch.setattr(vision, "generate_json", lambda prompt, *a, **kw: (calls.append(prompt) or _table(), "test"))
    vision.read_board(file, source=True)
    vision.read_board(file)
    assert "русской форме" in calls[0] and "без перевода" in calls[1]
    assert all("Юг |" not in text for text in calls)


def test_missing_glyph_does_not_turn_into_a_square_in_title_or_grid():
    with pytest.raises(ValueError, match="символ"):
        plan_layout("main", "ФАКТ", "Текст ⚽", {})
    layout = plan_layout("infographic", "ТАБЛИЦА", "Результаты", {})
    assert plan_grid({**_table(), "facts": ["Клуб | Статус", "Север | ✓"]}, layout) is None


@pytest.mark.parametrize("model,field", [("ChatGPT", "input_urls"), ("Nano Banana", "image_input")])
def test_two_reference_request_order(tmp_path, monkeypatch, model, field):
    _source(tmp_path, "Капитан вернулся на поле", "news", size=(720, 1200))
    monkeypatch.setenv("KIE_MODEL", model)
    monkeypatch.delenv("KIE_MODELS", raising=False)
    monkeypatch.setattr(flux, "upload_reference_cached", lambda path: "style" if path == reference_image("feature") else None)
    monkeypatch.setattr(flux, "upload_image", lambda path: "source" if path.name == "source.jpg" else None)
    payloads = []

    def create(urls, prompt, model):
        payloads.append(flux.task_payload(model, urls, prompt))
        return "one"

    monkeypatch.setattr(flux, "_create_task", create)
    monkeypatch.setattr(flux, "_wait", lambda *a, **kw: "result")
    monkeypatch.setattr(flux, "_save_card", lambda url, dest, size: _field(dest))
    assert compose_photo.compose(tmp_path) == compose_photo.compose(tmp_path) == 0
    assert len(payloads) == 1 and payloads[0]["input"][field] == ["style", "source"]
    assert "Вертикальный кадр" in payloads[0]["input"]["prompt"]


@pytest.mark.parametrize("action,title,scene", [
    ("news", "«Север» подписал контракт на поставку формы", "contract"),
    ("transfer", "«Север» подписал Артёма Волкова", "transfer"),
    ("news", "Капитан перешёл в «Восток»", "transfer"),
    ("news", "Капитан перешёл на новую схему", "main"),
    ("news", "Защитница не перешла в «Восток»", "denial"),
    ("transfer", "«Север» предложил 12 млн евро за Волкова", "offer"),
    ("transfer", "Клуб ведёт переговоры о переходе Волкова", "talks"),
    ("transfer", "«Восток» арендовал вратаря", "loan"),
    ("transfer", "«Восток» опроверг переход вратаря", "denial"),
    ("injury", "Капитан выбыл из-за травмы", "injury"),
    ("injury", "Капитан вернулся в строй после травмы", "return"),
    ("injury", "Капитан избежал травмы", "main"),
    ("sack", "Тренера отправили в отставку", "sack"),
    ("news", "Тренер возглавил «Север»", "appointment"),
    ("news", "«Север» и «Юг» сыграют на новой арене", "fixture"),
    ("news", "Умер бывший тренер «Севера»", "memorial"),
    ("news", "СМИ опровергли слух о том, что тренер умер", "denial"),
    ("news", "Решение не стало сюрпризом", "main"),
    ("record", "Капитан побил рекорд клуба — 30 голов", "record"),
    ("lineup", "Объявлен состав на матч", "lineup"),
])
def test_automatic_scene_and_badge_agree(action, title, scene):
    story = {"title": title, "action": action}
    plan = art.cover_plan(story, {}, {})
    assert plan["scene"] == scene
    for model in flux.MODELS:
        prompt = art.build_prompt(story, {}, plan["template"], art.card_facts(story, {}), model=model)
        assert art.PHOTO_LAYOUT[scene] in prompt and f"Рубрика: {plan['badge']}" in prompt
        assert prompt.count(title) == prompt.count(footer()) == 1
        if scene == "memorial":
            assert "Чистые насыщенные цвета" not in prompt


def test_variants_differ_across_stories_but_not_retries():
    title = "Клуб купил защитника за 35 млн евро"

    def prompts():
        return [art.build_prompt({"url": f"https://t.me/demo/{i}"}, {"title": title}, "transfer",
                                 {"amount": "35 млн евро"}) for i in range(30)]

    variants = prompts()
    assert variants == prompts() and len(set(variants)) == 3
    assert all(p.count("35 млн евро") == 1 and "Выноска:" not in p for p in variants)


def test_comparison_prompt_and_ocr_preserve_middle_header_cell():
    rows = ["Север | Показатель | Восток", "58% | Владение | 42%", "14 | Удары | 9",
            "6 | В створ | 3", "7 | Угловые | 4", "10 | Фолы | 12"]
    data = {"facts": rows, "subtype": "comparison", "data_complete": True}
    for model in flux.MODELS:
        prompt = art.infographic_prompt(data, "Дерби в цифрах", model=model)
        assert "6 × 3" in prompt and "средней ячейки" in prompt and prompt.splitlines()[-6:] == rows
        assert "6 × 3" not in art.infographic_prompt({**data, "subtype": "lineup"}, "Состав", model=model)
    assert vision.board_error(data, {**data, "facts": ["Север | | Восток", *rows[1:]]}) == "расхождение в строке 1"


@pytest.mark.parametrize("rows", [[], ["|||"], [" | | "], ["x\n"], ["x\ry"], [None], "строка"])
def test_missing_or_ambiguous_board_rows_rejected(rows):
    with pytest.raises(ValueError):
        art.infographic_prompt({"facts": rows}, "Матч")


@pytest.mark.parametrize("text", [
    "Зарплата — 10 млн евро.", "Рыночная стоимость — 10 млн евро.", "Заплатят около 10 млн евро.",
    "Клуб заплатит 10 млн евро и ещё 5 млн евро.", "Цена — до 10 млн евро.",
])
def test_price_plaque_never_uses_a_salary_estimate_or_range(text):
    copy = {"title": "«Север» купил защитника", "paragraphs": [text]}
    assert not art.cover_plan({"action": "transfer"}, copy, {})["detail"]


def test_detail_changes_block_reuse_and_reach_critic(tmp_path, monkeypatch):
    import pipeline
    import write_copy

    title = "«Север» выиграл дерби"
    _source(tmp_path, title, "result")
    write_json(tmp_path / "copy.json", {"title": title, "paragraphs": ["Счёт — 2:1."]})
    calls = []

    def render(photo, reference, prompt, dest, *, model):
        calls.append(prompt)
        _field(dest)
        return {"model": model["id"], "task_id": "one"}

    monkeypatch.setattr(compose_photo, "render_card", render)
    assert compose_photo.compose(tmp_path) == 0
    write_json(tmp_path / "caption.json", {"plain": title})
    brief = pipeline.write_critic_brief(tmp_path).read_text()
    assert "2 : 1" in brief and "2 : 1" in write_copy.cover_note(tmp_path)
    assert "Выноска: 2 : 1" in calls[0]
    write_json(tmp_path / "copy.json", {"title": title, "paragraphs": ["Счёт — 3:1."]})
    assert compose_photo.compose(tmp_path, refresh_only=True) == compose_photo.compose(tmp_path) == 1
    assert len(calls) == 1


def test_catalog_matches_real_prompts_without_network(monkeypatch):
    import preview_prompts

    monkeypatch.setattr(flux, "_create_task", lambda *a, **kw: pytest.fail("paid job"))
    catalog = preview_prompts.catalog()
    assert catalog.count("### ChatGPT Images") == catalog.count("### Nano Banana") == 17
    assert catalog.count("Рубрика: СРАВНЕНИЕ") == 2 and catalog.count("Выноска: 12 млн евро") == 2
    assert "Рубрика: ТРАВМА" in catalog and "Рубрика: ВОЗВРАЩЕНИЕ" in catalog


@pytest.mark.parametrize("title,expected", [
    ("Капитан перешёл на новую схему", "main"),
    ("Клуб подписал соглашение со спонсором", "main"),
    ("Клуб арендовал стадион на месяц", "main"),
    ("Форвард перешёл в ЦСКА", "transfer"),
    ("Голкипер вернулся после травмы", "return"),
    ("Капитан вернулся после тяжёлой травмы", "return"),
    ("Игрок не выбыл из-за травмы", "main"),
    ("Защитник получил травму в матче 2:0", "injury"),
    ("Матч отменён из-за ливня", "schedule"),
    ("Встречу перенесли на пятницу", "schedule"),
    ("Игру не отменили", "main"),
    ("Клуб опроверг слух о том, что матч отменён", "denial"),
])
def test_scene_after_feed_classification(title, expected):
    from newsagent.lexicon import detect_action

    story = {"title": title, "action": detect_action(title)}
    plan = art.cover_plan(story, {"title": title}, {})
    assert plan["scene"] == expected
