import importlib.util
from pathlib import Path

from newsagent.copytext import (
    BOLD_SPAN_RULE,
    clause_outside_title,
    detach_quote,
    engagement_line,
    keep_summary_fact,
    list_teaser_without_names,
    quote_off_plot,
    repeats_quote,
    value_update_without_amount,
)


def _write_copy():
    path = Path(__file__).resolve().parents[1] / "scripts" / "write_copy.py"
    spec = importlib.util.spec_from_file_location("write_copy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_quote_leaves_the_title_and_stays_in_its_block():
    title, paragraphs, quote = detach_quote(
        "«Галатасарай» показал, как Батраков праздновал с фанатами: «Превратили стадион в Лилле в «Али Сами Йен»",
        ["На матче с «Лиллем» было 4:2, клуб отдельно отметил Алексея Батракова."],
        "Превратили стадион в Лилле в «Али Сами Йен»",
    )
    assert "Али Сами" not in title
    assert "4:2" in paragraphs[0]
    assert quote == "Превратили стадион в Лилле в «Али Сами Йен»"
    assert not repeats_quote(title, paragraphs, quote)


def test_paragraph_that_only_repeats_the_title_is_dropped():
    title, paragraphs, quote = detach_quote(
        "Батраков праздновал с фанатами",
        ["Батраков праздновал с фанатами"],
        "",
    )
    assert title == "Батраков праздновал с фанатами"
    assert paragraphs == []
    assert quote == ""


def test_paraphrase_of_the_title_is_dropped_and_the_quote_stays():
    title, paragraphs, quote = detach_quote(
        "Лионель Месси высказался об игре за «Барселону»",
        ["Лионель Месси поделился воспоминаниями о периоде выступлений за «Барселону»."],
        "Особенные чувства. Мы выиграли все и наслаждались победами, игрой и тренировками",
    )
    assert paragraphs == []
    assert quote.startswith("Особенные чувства")
    assert "Месси" in title


def test_paragraph_with_a_new_club_stays():
    title, paragraphs, quote = detach_quote(
        "«Хетафе» хочет подписать Серхио Рамоса зимой",
        ["Летом футболист покинул «Монтеррей»."],
        "",
    )
    assert paragraphs == ["Летом футболист покинул «Монтеррей»."]
    assert quote == ""


def test_summary_fact_stays_when_the_title_covers_the_story():
    title = "«ПСЖ» доволен Сафоновым и не будет искать нового вратаря зимой"
    summary = "«ПСЖ» не будет покупать нового вратаря в зимнее трансферное окно, несмотря на слухи."
    paragraphs = keep_summary_fact(title, [], summary)
    assert paragraphs == [summary]
    assert clause_outside_title(title, paragraphs[0]) == "несмотря на слухи"
    copy = _write_copy().normalize(
        {"title": title, "paragraphs": [], "bold_spans": [], "quote_text": "", "quote_author": ""},
        "source",
        summary=summary,
    )
    assert copy["paragraphs"] == [summary]
    assert copy["bold_spans"] == ["несмотря на слухи"]


def test_same_summary_does_not_become_a_second_title():
    title = "Батраков праздновал с фанатами"
    assert keep_summary_fact(title, [], title) == []


def test_engagement_teaser_not_in_body():
    title = "Дизайн третьего комплекта формы «Барселоны» на следующий сезон"
    assert engagement_line("Как вам?")
    assert keep_summary_fact(title, [], "Как вам?") == []
    _, paragraphs, _ = detach_quote(title, ["Как вам?"], "")
    assert paragraphs == []
    copy = _write_copy().normalize(
        {
            "title": title,
            "paragraphs": ["Как вам?"],
            "bold_spans": [],
            "quote_text": "",
            "quote_author": "",
        },
        "source",
        summary="Как вам?",
    )
    assert copy["paragraphs"] == []
    assert copy["bold_spans"] == []


def test_invented_person_is_not_in_the_source():
    from newsagent.copytext import invented_persons

    source = "Сафонову прилетела порция комплиментов от Луиса Энрике"
    assert invented_persons("Сможет ли он побороться с Доннарумой?", source) == ["Доннарумой"]
    assert invented_persons("Сегодня хвалят Сафонову", source) == []
    assert invented_persons(source, source) == []


def test_prompt_asks_for_the_key_name_when_there_is_no_number():
    assert "ключевое имя" in BOLD_SPAN_RULE
    text = _write_copy().prompt(
        {"title": "Кэррик остаётся", "summary": "Рассматривают Нагельсманна", "url": ""},
        "Кэррик остаётся\nРассматривают Нагельсманна",
        "policy",
    )
    assert "ключевое имя человека" in text
    assert "Имя не выдумывай" in text


def test_telegram_source_asks_for_a_light_rewrite_instead_of_keeping_the_post():
    module = _write_copy()
    story = {"title": "КАРРИК ОСТАЁТСЯ!", "summary": "Рассматривают Нагельсманна", "url": "https://t.me/goaltime2026/1"}
    site = module.prompt(story, "Кэррик остаётся", "policy")
    telegram = module.prompt({**story, "source_kind": "telegram"}, "Кэррик остаётся", "policy")
    assert "лёгкий рерайт" in telegram and "без капса" in telegram
    assert "почти оставь" not in telegram
    assert "почти оставь" in site and "лёгкий рерайт" not in site


def test_list_teaser_without_names_catches_la_liga_infographic():
    assert list_teaser_without_names(
        "Самые дорогие трансферы в истории клубов Ла Лиги",
        ["При подсчёте учитывается только 1 игрок от каждого клуба."],
        "Самые дорогие трансферы в истории клубов, которые играли в Ла Лиге.\n(В учет идёт только 1 игрок от каждого клуба)",
    )


def test_a_quote_about_another_plot_is_dropped_whoever_speaks():
    party = "Рождественская вечеринка «Баварии» прошла в напряжённой обстановке"
    party_body = ["Мусиала и Олисе покинули командное мероприятие уже через 68 минут."]
    assert quote_off_plot(party, party_body, {"text": "Моя реабилитация проходит очень хорошо!", "author": "Кейн"})
    assert quote_off_plot(
        "Мусиала пропустит матч с «Интером» из-за повреждения бедра",
        ["Полузащитник «Баварии» выбыл на три недели."],
        {"text": "Я уже обо всём договорился с новым клубом", "author": "Лаутаро"},
    )
    assert not quote_off_plot(
        "Кейн рассказал, как идёт восстановление",
        ["Нападающий «Баварии» доволен прогрессом."],
        {"text": "Моя реабилитация проходит очень хорошо!", "author": "Кейн"},
    )
    assert not quote_off_plot(party, party_body, {"text": "Вечер вышел тяжёлым", "author": "Компани"})
    assert not quote_off_plot(
        "«Атлетико» обыграл «Севилью» в домашнем матче",
        ["Победу принёс гол Гризманна."],
        {"text": "Мы были сильнее в единоборствах", "author": "Симеоне"},
    )


def test_a_figure_story_without_a_figure_is_empty():
    assert value_update_without_amount(
        "Transfermarkt обновил рыночные стоимости игроков АПЛ",
        ["Новую оценку получил защитник «Манчестер Сити» Абдукодир Хусанов."],
    )
    assert value_update_without_amount(
        "Бомбардиры Серии A: таблица после 15 тура",
        ["Лидером гонки стал Лаутаро Мартинес."],
    )
    assert value_update_without_amount(
        "Сафонов установил рекорд стоимости среди россиян",
        ["Голкипер ПСЖ обновил личную планку."],
    )
    assert not value_update_without_amount(
        "Transfermarkt обновил рыночные стоимости игроков АПЛ",
        ["Абдукодир Хусанов подорожал до 40 млн евро."],
    )
    assert not value_update_without_amount(
        "Бомбардиры Серии A: таблица после 15 тура",
        ["Лаутаро Мартинес забил 12 голов."],
    )
    assert not value_update_without_amount(
        "«Наполи» объявило нового главного тренера",
        ["Конте возглавит команду со следующего сезона."],
    )


def test_off_plot_quote_is_dropped_before_publish():
    copy = _write_copy().normalize(
        {
            "title": "Рождественская вечеринка «Баварии» прошла в напряжённой обстановке",
            "paragraphs": ["Мусиала и Олисе покинули командное мероприятие уже через 68 минут."],
            "bold_spans": ["68"],
            "quote_text": "Моя реабилитация проходит очень хорошо!",
            "quote_author": "Кейн",
        },
        "source",
    )
    assert copy["quote"] is None
    assert "68" in copy["paragraphs"][0]


def test_copy_prompt_keeps_a_figure_from_the_value_board():
    text = _write_copy().prompt(
        {
            "title": "Transfermarkt обновил рыночные стоимости игроков АПЛ",
            "summary": "",
            "url": "https://t.me/src/1",
            "visual": "infographic",
        },
        "Transfermarkt обновил рыночные стоимости",
        "policy",
        kind={"facts": ["Хусанов — 40 млн евро"], "numbers": ["40", "25", "18"]},
    )
    assert "40 млн евро" in text
    assert "хотя бы одна цифра" in text
    assert "один сюжет" in text


def test_list_teaser_allows_injury_list_with_surnames():
    assert not list_teaser_without_names(
        "Список травмированных игроков «Баварии» перед матчем с «Атлетико»:",
        ["В список вошли Гнабри, Мусиала, Нойер и Олисе."],
        "",
    )
