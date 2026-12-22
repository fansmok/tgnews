from PIL import Image

from newsagent.checks import machine_check
from newsagent.runtime import write_json


def _ready_run(tmp_path):
    Image.new("RGB", (800, 600), "green").save(tmp_path / "photo.jpg")
    Image.new("RGB", (600, 600), "green").save(tmp_path / "designed.jpg")
    write_json(
        tmp_path / "story.json",
        {
            "url": "https://example.com/news",
            "title": "Новая футбольная новость",
            "summary": "",
            "clubs": [],
            "competitions": [],
            "action": "news",
        },
    )
    write_json(
        tmp_path / "copy.json",
        {
            "title": "Новая футбольная новость",
            "paragraphs": [],
            "bold_spans": [],
            "quote": None,
            "source_text": "",
        },
    )
    write_json(
        tmp_path / "emoji.json",
        {
            "title_emoji": {
                "custom_emoji_id": "5382357040008021292",
                "fallback": "🆕",
                "tags": ["news"],
                "set_name": "NewsEmoji",
            },
            "paragraph_emoji": [],
        },
    )
    write_json(tmp_path / "voice.json", {"comment": None, "reason": "not_needed"})
    write_json(
        tmp_path / "photo.json",
        {"status": "ok", "file": "photo.jpg", "width": 800, "height": 600},
    )
    write_json(
        tmp_path / "design.json",
        {"status": "ok", "file": "designed.jpg", "width": 600, "height": 600},
    )
    write_json(tmp_path / "photo-review.json", {"verdict": "PASS"})
    write_json(tmp_path / "slot-plan.json", {"publish_at": "2026-10-22T22:00:00+03:00", "reason": "regular"})
    write_json(tmp_path / "memory-decision.json", {"duplicate": False})


def test_machine_requires_designed_image_and_photo_review(tmp_path):
    _ready_run(tmp_path)
    assert machine_check(tmp_path)["status"] == "PASS"

    (tmp_path / "designed.jpg").unlink()
    report = machine_check(tmp_path)
    assert report["status"] == "FAIL"
    assert report["checks"]["design"]["status"] == "FAIL"


def test_machine_rejects_raw_photo_and_a_match_that_already_happened(tmp_path):
    _ready_run(tmp_path)
    design = {
        "status": "ok",
        "file": "designed.jpg",
        "width": 600,
        "height": 600,
        "engine": "photo",
    }
    write_json(tmp_path / "design.json", design)
    report = machine_check(tmp_path)
    assert report["checks"]["design"]["status"] == "FAIL"

    design["fallback"] = "source"
    write_json(tmp_path / "design.json", design)
    assert machine_check(tmp_path)["checks"]["design"]["status"] == "FAIL"
    original = {**design, "file": "photo.jpg", "width": 800}
    write_json(tmp_path / "design.json", original)
    assert machine_check(tmp_path)["checks"]["design"]["status"] == "PASS"
    design.pop("fallback")

    design["engine"] = "infographic-frame"
    write_json(tmp_path / "design.json", design)
    assert machine_check(tmp_path)["checks"]["design"]["status"] == "FAIL"

    design["engine"] = "nano-banana"
    write_json(tmp_path / "design.json", design)
    write_json(
        tmp_path / "copy.json",
        {
            "title": "«Арсенал» и «Реал» готовятся к главному матчу вечера",
            "paragraphs": ["Стартовые составы уже известны"],
            "bold_spans": [],
            "quote": None,
            "source_text": "«Арсенал» и «Реал» готовятся к главному матчу вечера",
        },
    )
    write_json(
        tmp_path / "story.json",
        {
            "url": "https://example.com/preview",
            "title": "«Арсенал» и «Реал» готовятся к главному матчу вечера",
            "summary": "Стартовые составы уже известны",
            "clubs": ["arsenal", "real-madrid"],
            "competitions": [],
            "action": "news",
            "age_hours": 20,
            "published_at": "2026-12-09T18:00:00+00:00",
        },
    )
    report = machine_check(tmp_path)
    assert report["checks"]["stale"]["status"] == "FAIL"
    assert report["checks"]["stale"]["detail"] == "preview"


def test_machine_rejects_photo_review_rework(tmp_path):
    _ready_run(tmp_path)
    write_json(tmp_path / "photo-review.json", {"verdict": "REWORK", "target": "fn-design"})
    report = machine_check(tmp_path)
    assert report["status"] == "FAIL"
    assert report["checks"]["photo_review"]["status"] == "FAIL"


def test_machine_allows_title_only_when_body_is_engagement_teaser(tmp_path):
    _ready_run(tmp_path)
    title = "Дизайн третьего комплекта формы «Барселоны» на следующий сезон"
    write_json(
        tmp_path / "copy.json",
        {
            "title": title,
            "paragraphs": [],
            "bold_spans": [],
            "quote": None,
            "source_text": f"{title}\nКак вам?",
        },
    )
    report = machine_check(tmp_path)
    assert report["checks"]["bold_spans"]["status"] == "PASS"


def test_machine_rejects_a_person_the_source_does_not_name(tmp_path):
    _ready_run(tmp_path)
    source = "Сафонову прилетела порция комплиментов от Луиса Энрике"
    write_json(
        tmp_path / "story.json",
        {
            "url": "https://t.me/sportsru/1",
            "title": source,
            "summary": source,
            "clubs": ["psg"],
            "competitions": [],
            "action": "news",
        },
    )
    write_json(
        tmp_path / "copy.json",
        {
            "title": "Сафонову прилетели комплименты от Энрике",
            "paragraphs": ["Он в порядке."],
            "bold_spans": [],
            "quote": None,
            "source_text": source,
        },
    )
    write_json(
        tmp_path / "voice.json",
        {"comment": "Сможет ли он побороться с Доннарумой?\n👍 — да", "reason": "poll"},
    )
    report = machine_check(tmp_path)
    assert report["status"] == "FAIL"
    assert "Доннарумой" in report["checks"]["comment"]["detail"]


def test_machine_rejects_an_off_plot_quote_and_a_valueless_market_update(tmp_path):
    _ready_run(tmp_path)
    write_json(
        tmp_path / "copy.json",
        {
            "title": "Рождественская вечеринка «Баварии» прошла в напряжённой обстановке",
            "paragraphs": ["Мусиала и Олисе покинули командное мероприятие уже через 68 минут."],
            "bold_spans": ["68"],
            "quote": {"text": "Моя реабилитация проходит очень хорошо!", "author": "Кейн"},
            "source_text": "Рождественская вечеринка «Баварии» прошла в напряжённой обстановке",
        },
    )
    report = machine_check(tmp_path)
    assert report["status"] == "FAIL"
    assert report["checks"]["quote"]["detail"] == "цитата не про этот сюжет"

    _ready_run(tmp_path)
    write_json(
        tmp_path / "copy.json",
        {
            "title": "Transfermarkt обновил рыночные стоимости игроков АПЛ",
            "paragraphs": ["Новую оценку получил защитник «Манчестер Сити» Абдукодир Хусанов."],
            "bold_spans": ["Абдукодир Хусанов"],
            "quote": None,
            "source_text": "Transfermarkt обновил рыночные стоимости игроков АПЛ",
        },
    )
    report = machine_check(tmp_path)
    assert report["status"] == "FAIL"
    assert report["checks"]["figures"]["status"] == "FAIL"


def test_machine_rejects_list_teaser_without_names(tmp_path):
    _ready_run(tmp_path)
    write_json(
        tmp_path / "copy.json",
        {
            "title": "Самые дорогие трансферы в истории клубов Ла Лиги",
            "paragraphs": ["При подсчёте учитывается только 1 игрок от каждого клуба."],
            "bold_spans": ["1 игрок от каждого клуба"],
            "quote": None,
            "source_text": "Самые дорогие трансферы в истории клубов, которые играли в Ла Лиге.\n(В учет идёт только 1 игрок от каждого клуба)",
        },
    )
    report = machine_check(tmp_path)
    assert report["status"] == "FAIL"
    assert report["checks"]["subject"]["status"] == "FAIL"
    _ready_run(tmp_path)
    copy = {
        "title": "Новая футбольная новость",
        "paragraphs": ["😀" * 600],
        "bold_spans": ["😀"],
        "quote": None,
        "source_text": "",
    }
    write_json(tmp_path / "copy.json", copy)
    report = machine_check(tmp_path)
    assert report["status"] == "FAIL"
    assert report["checks"]["length"]["status"] == "FAIL"


def test_machine_rejects_a_digest_whose_cover_is_another_story(tmp_path):
    _ready_run(tmp_path)
    write_json(
        tmp_path / "story.json",
        {
            "url": "https://t.me/championat/90099",
            "title": "Марат Сафин путешествует, а мы читаем дайджест",
            "summary": "Таблица РПЛ за год. «Зенит» — лучший не только по очкам",
            "clubs": ["spartak", "cska"],
            "competitions": [],
            "action": "news",
        },
    )
    write_json(
        tmp_path / "copy.json",
        {
            "title": "«Зенит» стал лучшим в таблице РПЛ по итогам года",
            "paragraphs": ["«Спартак» и ЦСКА разочаровали результатами."],
            "bold_spans": ["разочаровали результатами"],
            "quote": None,
            "source_text": "Марат Сафин путешествует, а мы читаем дайджест\nТаблица РПЛ за год.",
        },
    )
    report = machine_check(tmp_path)
    assert report["status"] == "FAIL"
    assert report["checks"]["digest"]["status"] == "FAIL"
