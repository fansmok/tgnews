"""От сырого Telegram до подписанного черновика. Внешних запросов нет."""
import sys
from pathlib import Path

import pytest
from PIL import Image

from newsagent import art, flux, vision
from newsagent.caption import render_post, utf16_len
from newsagent.checks import machine_check
from newsagent.editing import caption_board, keep_comparison, keep_ranking, ranking_issue, short_ranking, wording_issue
from newsagent.lexicon import load_lexicon
from newsagent.runtime import iso, now_msk, read_json, write_json
from newsagent.telegram_news import clean_post, post_to_item

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import inspect_photo
import place_emoji
import write_copy
import write_voice

ATTENDANCE = """🥩 Три матча с участием «Спартака» стали самыми посещаемыми в 2026 году. Два из них — с «Зенитом» в Петербурге

1️⃣ Суперфинал Фонбет Кубка России «Спартак» — «Краснодар» в «Лужниках» собрал 72 978 зрителей

2️⃣ Матч 21-го тура прошлого сезона «Зенит» — «Спартак» посетили 57 777 болельщиков. Лучший результат в РПЛ в 2026 году

3️⃣ 52 150 зрителей пришли на кубковую игру между «Зенитом» и «Спартаком» 8 апреля"""
REACTION = ("Даже обычно невозмутимый Майкл Олисе не сдержал улыбки при виде высоченного Виктора Вембаньямы "
            "– разница в росте между звездами НБА и Бундеслиги составляет 40 сантиметров")


def test_plain_html_and_entity_offsets_without_body():
    fallback = {"fallback": "⚽"}
    post = {"title": "Клуб открыл арену", "paragraphs": [" ", "\n\n"],
            "comment": "🔥 — Уже хочу на трибуну\n \n\n👍 — И я", "title_emoji": [fallback, fallback]}
    caption = render_post(post)
    assert caption["plain"] == "⚽ Клуб открыл арену\n\n🔥 — Уже хочу на трибуну\n👍 — И я"
    assert "\n\n\n" not in caption["html"]
    fire = next(e for e in caption["entities"] if e["type"] == "custom_emoji")
    assert fire["offset"] == utf16_len("⚽ Клуб открыл арену\n\n")
    assert render_post({"title": "Событие"})["plain"] == "Событие"
    quoted = render_post({"title": "Событие", "quote": {"text": "Оценка"}, "comment": "Реплика"})
    assert quoted["plain"] == "Событие\n\n«Оценка»\n\nРеплика"


def test_preserve_subject_and_contrast_not_a_bare_number():
    copy = keep_comparison(REACTION)
    assert "обычно невозмутимый" in copy["title"]
    assert "Разница в росте" in copy["paragraphs"][0]
    assert copy["bold_spans"] == ["40 сантиметров"]
    assert not wording_issue(REACTION, " ".join([copy["title"], *copy["paragraphs"]]))
    assert wording_issue(REACTION, "Майкл Олисе улыбнулся Виктору Вембаньяме — между звёздами 40 см")
    other = "Капитан встретился с самым молодым игроком команды. Разница в возрасте — 18 лет"
    assert keep_comparison(other)["bold_spans"] == ["18 лет"]
    assert not keep_comparison(other + " https://example.org")


def test_record_requires_evidence_and_specific_terms():
    source = "«Север» забил 38 голов за первые 16 туров"
    assert wording_issue(source, "«Север» обновил рубеж результативности за первые 16 туров")
    assert wording_issue(source, "«Север» установил рекорд лиги — 38 голов")
    assert not wording_issue(source, "«Север» преодолел рубеж в 30 голов")
    assert not wording_issue(source + " — рекорд клуба", source + " и побил клубный рекорд")
    assert write_voice.normalize({"comment": "🔥 — такой старт по голам в Серии А запомнят"}, "test")["comment"] is None
    assert write_voice.normalize({"comment": "🔥 — И это без основного форварда!"}, "test")["comment"]


@pytest.mark.parametrize("markers", [("1.", "2."), ("1)", "2)"), ("🥇", "🥈"), ("1️⃣", "2️⃣")])
def test_ranked_rows_remain_bound_to_values(markers):
    post = clean_post(f"Лидеры лиги по голам\n{markers[0]} «Север» — 21 гол\n{markers[1]} «Юг» — 17 голов")
    rows = short_ranking(post)
    copy = keep_ranking(post)
    assert not ranking_issue(rows, copy["paragraphs"])
    assert ranking_issue(rows, ["1) «Север» — 17 голов", "2) «Юг» — 21 гол"])
    assert ranking_issue(rows, ["1) «Юг» — 21 гол", "2) «Север» — 17 голов"])
    assert ranking_issue(rows, ["Лидирует «Север» с 21 голом, у «Юга» 17"])
    assert not keep_ranking(post.replace("Лидеры лиги по голам", "Кто лучший?"))
    assert not keep_ranking(post.replace("Лидеры лиги по голам", "Дайджест"))
    assert not keep_ranking(post + "\n3) Реклама букмекера даёт 5 баллов")


def test_attendance_pipeline_keeps_the_news_and_creates_data_art(tmp_path, monkeypatch):
    now = now_msk()
    story = post_to_item({"text": ATTENDANCE, "message_at": now, "photos": ["source"],
                          "url": "https://t.me/test/1"}, {"id": "test"}, now, 8, load_lexicon())
    assert story and story["action"] != "result"
    Image.new("RGB", (900, 650), "green").save(tmp_path / "photo.jpg")
    write_json(tmp_path / "story.json", story)
    write_json(tmp_path / "photo.json", {"status": "ok", "file": "photo.jpg", "width": 900, "height": 650,
                                        "source_url": "source", "story_url": story["url"]})
    write_json(tmp_path / "slot-plan.json", {"publish_at": iso(now)})
    write_json(tmp_path / "memory-decision.json", {"duplicate": False})
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(tmp_path)])
    monkeypatch.setenv("KIE_API_KEY", "fake")
    monkeypatch.setattr(inspect_photo, "analyze", lambda *_: {"kind": "photo", "news_in_image": False})
    monkeypatch.setattr(inspect_photo, "read_board", lambda *_a, **_kw: pytest.fail("photo has no table"))
    monkeypatch.setattr(write_copy, "generate_json", lambda *_a, **_kw: pytest.fail("unnecessary rewrite"))
    monkeypatch.setattr(write_voice, "generate_json", lambda *_a, **_kw: ({"comment": "🤔 — Теперь бы такой же аншлаг в будни", "reason": "cheer"}, "test"))
    assert inspect_photo.main() == inspect_photo.main() == 0
    assert write_copy.main() == write_voice.main() == place_emoji.main() == 0
    story = read_json(tmp_path / "story.json")
    copy = read_json(tmp_path / "copy.json")
    kind = read_json(tmp_path / "photo-kind.json")
    assert story["visual"] == "infographic" and kind["board_origin"] == "caption"
    assert set(story["clubs"]) == {"spartak", "zenit"}
    assert kind["numbers"] == ["1", "72978", "2", "21", "57777", "2026", "3", "52150", "8"]
    assert copy["title"].startswith("Три матча с участием") and "Два из них" in copy["title"]
    result = machine_check(tmp_path, draft=True)
    assert result["status"] == "PASS", {k: v for k, v in result["checks"].items() if v["status"] == "FAIL"}
    plain = result["caption"]["plain"]
    assert "Фонбет" not in plain and "🆕" not in plain
    assert plain.split("\n\n")[1:-1] == copy["paragraphs"]
    assert plain.endswith("такой же аншлаг в будни")
    assert plain.index("72 978") < plain.index("57 777") < plain.index("52 150")
    assert "8 апреля" in plain and "РПЛ" in plain
    for model in flux.MODELS[1:]:
        prompt = art.infographic_prompt(kind, copy["title"], model=model)
        assert "Без внешней рамки" in prompt and "цельная рамка" not in prompt
        assert "атмосферный фон" in prompt and "Фонбет" not in prompt
        assert prompt.splitlines()[-3:] == kind["facts"]
    assert vision.board_error(kind, {**kind, "facts": kind["facts"][::-1]})
    write_json(tmp_path / "copy.json", {**copy, "paragraphs": ["Два топовых матча в Петербурге"]})
    assert machine_check(tmp_path, draft=True)["checks"]["paragraphs"]["status"] == "FAIL"


def test_real_infographic_takes_priority_over_caption(tmp_path, monkeypatch):
    story = {"source_kind": "telegram", "post_text": clean_post(ATTENDANCE)}
    assert caption_board(story)
    write_json(tmp_path / "story.json", story)
    write_json(tmp_path / "photo.json", {"status": "ok", "file": "photo.jpg"})
    Image.new("RGB", (900, 650), "green").save(tmp_path / "photo.jpg")
    board = {"kind": "infographic", "subtype": "ranking", "news_in_image": True, "data_complete": True,
             "facts": ["Команда | Матчи", "Север | 38"], "numbers": ["38"]}
    monkeypatch.setenv("KIE_API_KEY", "fake")
    monkeypatch.setattr(sys, "argv", ["test", "--run-dir", str(tmp_path)])
    monkeypatch.setattr(inspect_photo, "analyze", lambda *_: board)
    monkeypatch.setattr(inspect_photo, "read_board", lambda *_a, **_kw: board)
    assert inspect_photo.main() == 0
    assert read_json(tmp_path / "photo-kind.json")["facts"] == board["facts"]


def test_web_telegram_keeps_places_from_alt_but_ignores_other_image_text():
    from newsagent.channels import parse_public_html
    html = """<div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="test/42">
        <div class="tgme_widget_message_text">Рейтинг клубов по стоимости<br>
        <img alt="1️⃣">«Север» — 120 млн евро<br>
        <img alt="2️⃣">«Юг» — 110 млн евро<img alt="чужой текст"></div>
        <time datetime="2026-12-26T11:00:00+00:00"></time></div></div>"""
    row, = parse_public_html(html)
    assert short_ranking(clean_post(row["text"])) == ["«Север» — 120 млн евро", "«Юг» — 110 млн евро"]


def test_metric_not_lost_behind_period_and_competition():
    src = "За первые 16 туров чемпионата команда забила 42 гола. Это рекорд клуба"
    assert wording_issue(src, "Команда побила клубный рекорд результативности за 16 туров")
    assert not wording_issue(src, "У команды 42 гола за первые 16 туров — клубный рекорд")
    other = "Разница в возрасте между капитаном и дебютантом — 18 лет"
    assert wording_issue(other, "Капитан встретился с дебютантом, между ними 18 лет")
    assert not wording_issue(other, "Капитан на 18 лет старше дебютанта")
