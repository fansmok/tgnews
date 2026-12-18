import os

from PIL import Image, ImageDraw

from newsagent import editor
from newsagent.branding import compose_infographic, crop_watermark, pick_template
from newsagent.gemini import GeminiUnavailable
from newsagent.vision import heuristic, is_infographic, label_for, needs_translation, same_numbers


def _table(path):
    image = Image.new("RGB", (900, 1200), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    for row in range(12):
        draw.rectangle((40, 60 + row * 90, 860, 120 + row * 90), fill=(20, 40, 120) if row % 2 else (230, 230, 240))
    image.save(path)
    return path


def _photo(path):
    image = Image.frombytes("RGB", (300, 300), os.urandom(300 * 300 * 3))
    image.save(path)
    return path


def test_heuristic_needs_both_a_caption_cue_and_a_flat_image(tmp_path):
    table = _table(tmp_path / "table.png")
    cue = {"title": "Турнирная таблица Ла Лиги после 15-го тура", "summary": "", "short_post": True}
    assert heuristic(cue, table)["kind"] == "infographic"
    assert is_infographic(heuristic(cue, table))
    plain = {"title": "Барселона обыграла Атлетико", "summary": "", "short_post": True}
    assert heuristic(plain, table)["kind"] == "photo"
    assert heuristic(cue, _photo(tmp_path / "photo.jpg"))["kind"] == "photo"
    portrait = {"title": "Сафонов установил рекорд стоимости", "summary": "35 млн евро", "short_post": True}
    assert heuristic(portrait, _photo(tmp_path / "portrait.jpg"))["kind"] == "photo"
    assert heuristic(portrait, _photo(tmp_path / "portrait.jpg"))["market_board"] is False
    board = {
        "title": "Бомбардиры Серии A: таблица после 15 тура",
        "summary": "Лидером гонки стал Лаутаро",
        "short_post": True,
    }
    listed = heuristic(board, table)
    assert listed["market_board"] is True
    assert listed["kind"] == "infographic"
    assert is_infographic(listed)


def test_vision_verdicts_and_labels():
    assert is_infographic({"kind": "infographic"})
    assert is_infographic({"kind": "poster", "news_in_image": True, "subtype": "nominees"})
    assert not is_infographic({"kind": "screenshot", "news_in_image": True, "subtype": "quote"})
    assert not is_infographic({"kind": "photo", "news_in_image": False})
    assert not is_infographic(
        {"kind": "infographic", "subtype": "stats", "news_in_image": True, "graphic_ratio": 0.22}
    )
    assert is_infographic(
        {"kind": "infographic", "subtype": "stats", "news_in_image": True, "graphic_ratio": 0.8}
    )
    assert is_infographic(
        {
            "kind": "screenshot",
            "subtype": "other",
            "news_in_image": True,
            "graphic_ratio": 0.3,
            "market_board": True,
            "numbers": ["40", "25", "18"],
        }
    )
    assert is_infographic(
        {
            "kind": "photo",
            "subtype": "other",
            "news_in_image": True,
            "market_board": True,
            "graphic_ratio": 0.28,
        }
    )
    assert not is_infographic(
        {
            "kind": "photo",
            "subtype": "other",
            "news_in_image": False,
            "market_board": True,
            "graphic_ratio": 0.2,
        }
    )
    assert is_infographic({"kind": "infographic", "subtype": "standings", "news_in_image": True})
    assert is_infographic(
        {
            "kind": "photo",
            "subtype": "ranking",
            "news_in_image": True,
            "facts": ["1. Сафонов", "2. Кордоба", "3. Агкацев", "4. Батраков", "5. Глушенков"],
        }
    )
    assert not is_infographic(
        {"kind": "photo", "subtype": "ranking", "news_in_image": True, "facts": ["Сафонов"]}
    )
    assert label_for({"subtype": "standings"}) == "ТАБЛИЦА"
    english = {"language": "en", "texts": [{"src": "Goals", "ru": "Голы"}]}
    assert needs_translation(english)
    assert not needs_translation({"language": "ru", "texts": [{"src": "Голы", "ru": "Голы"}]})


def test_translation_must_keep_every_number():
    assert same_numbers(["21", "1 200", "3,5"], ["3.5", "21", "1200"])
    assert not same_numbers(["21", "18"], ["21", "19"])
    assert not same_numbers([], [])


def test_infographic_is_framed_not_cropped(tmp_path):
    source = Image.open(_table(tmp_path / "table.png"))
    card, meta = compose_infographic(source, label="ТАБЛИЦА")
    assert card.size == (meta["width"], meta["height"])
    assert meta["template"] == "infographic"
    _x, _y, width, height = meta["slots"]["photo"]
    assert abs(width / height - source.width / source.height) < 0.01
    assert pick_template({"visual": "infographic", "title": "x"}, None) == "infographic"
    assert crop_watermark(source, "bottom", 0.5).size == source.size
    assert crop_watermark(source, "bottom", 0.08).height < source.height


def test_editor_falls_back_to_score_and_skip_sinks(monkeypatch):
    items = [{"title": "Ямаль травмирован", "score": 30}, {"title": "Подкаст", "score": 40}]

    def unavailable(*_args, **_kwargs):
        raise GeminiUnavailable("geo")

    monkeypatch.setattr(editor, "generate_json", unavailable)
    assert editor.rank(items)["ratings"] == {}

    answer = {"r": [{"id": 0, "i": 9, "skip": False}, {"id": 1, "i": 2, "skip": True}]}
    monkeypatch.setattr(editor, "generate_json", lambda *_a, **_k: (answer, "gemini-test"))
    ratings = editor.rank(items)["ratings"]
    assert editor.final_score(items[0], ratings[0]) > editor.final_score(items[1], ratings[1])
    assert editor.final_score(items[1], ratings[1]) < 0


def test_editor_rates_each_url_once(monkeypatch):
    calls = []

    def fake(prompt, *_a, **_k):
        calls.append(prompt)
        return {"r": [{"id": 0, "i": 7, "skip": False}]}, "gemini-test"

    monkeypatch.setattr(editor, "generate_json", fake)
    first = [{"url": "https://a", "title": "Ямаль травмирован", "score": 30}]
    editor.cached_ratings(first, [])
    known, engine = editor.cached_ratings(first, [])
    assert engine == "cache" and known["https://a"]["importance"] == 7
    editor.cached_ratings(first + [{"url": "https://b", "title": "Кейн забил", "score": 20}], [])
    assert len(calls) == 2 and "Ямаль" not in calls[1]


def test_plain_photo_never_calls_gemini_vision(tmp_path, monkeypatch):
    from newsagent import vision

    monkeypatch.setattr(vision, "generate_json", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("called")))
    story = {"title": "Барселона обыграла Атлетико в центральном матче тура Ла Лиги", "summary": "Победный гол забил Ямаль."}
    assert vision.analyze(story, _photo(tmp_path / "p.jpg"))["engine"] == "heuristic-skip"
