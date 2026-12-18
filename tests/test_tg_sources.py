from datetime import datetime, timedelta, timezone

from newsagent.tg_sources import (
    clean_post,
    collect_channels,
    fetch_channel,
    parse_preview,
    stale_reason,
)

NOW = datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc)
EMOJI = '<tg-emoji emoji-id="1"><i class="emoji" style="background-image:url(\'//x/e.png\')"><b>{}</b></i></tg-emoji>'


def message(channel: str, post_id: int, body: str, *, hours_ago: float = 1, photo: bool = True, forwarded: bool = False) -> str:
    moment = (NOW - timedelta(hours=hours_ago)).isoformat()
    photo_html = (
        f'<a class="tgme_widget_message_photo_wrap" style="width:800px;background-image:url(\'https://cdn4.telesco.pe/file/{post_id}.jpg\')"></a>'
        if photo
        else ""
    )
    forwarded_html = '<div class="tgme_widget_message_forwarded_from">Forwarded</div>' if forwarded else ""
    return f"""
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message" data-post="{channel}/{post_id}">
        {forwarded_html}{photo_html}
        <div class="tgme_widget_message_text">{body}</div>
        <a class="tgme_widget_message_date"><time datetime="{moment}"></time></a>
      </div>
    </div>"""


def page(*messages: str) -> str:
    return "<html><body>" + "".join(messages) + "</body></html>"


TEN_HAG = (
    EMOJI.format("😡") + " <b>Эрик тен Хаг</b> о <b>Криштиану Роналду:</b><br/><br/>"
    "<blockquote><i>«Он уже не мог заставлять себя преодолевать боль. Если ты не в форме в Премьер-лиге — у тебя нет шансов».</i></blockquote><br/><br/>"
    + EMOJI.format("💬") + "<b> Ваш вердикт: Верное решение тренера или нет?</b><br/><br/>"
    + EMOJI.format("❤️") + "<b>— Да, все по факту сказал.</b><br/>"
    + EMOJI.format("👎") + "<b>— Нет, не согласен..</b><br/><br/>"
    + EMOJI.format("😍") + "<b> Переходи и ставь на матчи ЛЧ</b><br/><b>Ссылка: </b>"
    '<a href="https://lkeh.pro/x"><b>https://lkeh.pro/x</b></a>'
)


def test_preview_text_drops_source_emoji_and_keeps_inline_phrases():
    parsed = parse_preview(page(message("tutoffside", 5834, TEN_HAG)))
    assert parsed[0]["post"] == "tutoffside/5834"
    assert parsed[0]["image_urls"] == ["https://cdn4.telesco.pe/file/5834.jpg"]
    text = parsed[0]["text"]
    assert text.splitlines()[0] == "Эрик тен Хаг о Криштиану Роналду:"
    assert not any(char in text for char in "😡💬❤👎😍")


def test_poll_signature_and_betting_tail_are_cut_but_the_quote_stays():
    text = parse_preview(page(message("tutoffside", 5834, TEN_HAG)))[0]["text"]
    cleaned, reason = clean_post(text)
    assert reason == ""
    assert "«Он уже не мог" in cleaned
    for leftover in ("ставь", "Ссылка", "lkeh.pro", "Ваш вердикт", "— Да", "— Нет"):
        assert leftover not in cleaned


def test_audience_poll_without_betting_is_not_a_story():
    body = (
        "Диктатор выходит! Винисиус в бешенстве!\n"
        "Затащит сейчас Реал?\n"
        "— Да, щас забьет!\n"
        "— Нет, не поможет..."
    )
    assert clean_post(body) == ("", "poll")


def test_news_with_a_trailing_poll_keeps_the_facts():
    body = (
        "«Реал» продлил контракт с Винисиусом до 2030 года\n"
        "Новое соглашение подписано в понедельник\n"
        "Кто доволен?\n"
        "— Да\n"
        "— Нет"
    )
    cleaned, reason = clean_post(body)
    assert reason == ""
    assert cleaned.splitlines() == [
        "«Реал» продлил контракт с Винисиусом до 2030 года",
        "Новое соглашение подписано в понедельник",
    ]


def test_betting_poll_about_vinicius_is_not_a_story():
    body = (
        "Диктатор выходит! Винисиус в бешенстве!\n"
        "Затащит сейчас Реал?\n"
        "— Да, щас забьет!\n"
        "— Нет, не поможет...\n"
        "Прямой эфир матча на 1WIN\n"
        "Поставить на матч онлайн\n"
        "Ссылка: https://vlk.by/3NX28g"
    )
    cleaned, reason = clean_post(body)
    assert cleaned == ""
    assert reason in {"ad", "poll"}


def test_betting_and_giveaway_posts_are_dropped_whole():
    for body in (
        "ЭКСПРЕСС НА 4 МАТЧА — КЭФФ 20.24\nАтлетико Мадрид - Бавария\nЗАБРАТЬ ЭТОТ ЭКСПРЕСС",
        "РАЗДАМ 500.000₽\nБез лишних слов - деньги разделю между 35-ю людьми, которые напишут мне в лс",
        "Вас упомянул администратор:\nСпециально для Вас, вход в VIP доступен ещё 30 минут",
    ):
        assert clean_post(body) == ("", "ad")


def test_every_kind_of_channel_plug_is_removed():
    news = "Фермин протёр сиденье для Рафиньи. В «Барсе» тоже завёлся диктатор"
    tails = [
        "Наш канал в MAX",
        "соцсети officialsportytv",
        "officialsportytv",
        "«Совспорт» в Telegram | MAX",
        "Подписывайтесь на ТАСС / Спорт в \"Максе\"",
        "@sportexpress",
        "Чемпионат: Telegram | MAX",
        "Подпишись на нас в МАХ",
        "Все рекорды сезона – в приложении ГОЛ",
        "YouTube | VK Видео",
        "VK Видео",
        "Бустани наш канал",
        "Видео: NHL Goals/X",
    ]
    for tail in tails:
        cleaned, reason = clean_post(f"{news}\n{tail}")
        assert reason == "", tail
        assert cleaned == news, tail
    kept, reason = clean_post("Моуринью заявил, что Эндрик не уйдёт из «Реала» в ближайшее трансферное окно")
    assert reason == ""
    assert "Моуринью" in kept
    asked, reason = clean_post("Игрок попросил подписчиков подождать с выводами о трансфере до конца недели")
    assert reason == ""
    assert "подписчиков" in asked


def test_max_channel_plug_is_not_a_fact():
    body = (
        "Фермин протёр сиденье для Рафиньи. В «Барсе» тоже завёлся диктатор\n"
        "Наш канал в MAX\n"
        "соцсети officialsportytv"
    )
    cleaned, reason = clean_post(body)
    assert reason == ""
    assert cleaned == "Фермин протёр сиденье для Рафиньи. В «Барсе» тоже завёлся диктатор"


def test_channel_signature_lines_are_removed():
    text = "«Манчестер Юнайтед» может рассмотреть продажу Бруну Фернандеша следующим летом\nКонтракт истекает в июне\nGOALTIME\nНаши каналы | Мы в Max"
    cleaned, _ = clean_post(text, ["GOALTIME"])
    assert cleaned.splitlines() == [
        "«Манчестер Юнайтед» может рассмотреть продажу Бруну Фернандеша следующим летом",
        "Контракт истекает в июне",
    ]


def test_overnight_recaps_are_stale_and_a_live_score_is_not():
    live = "«Барселона» открывает счет: Фермин забил гол на 12-й минуте домашнего матча Лиги чемпионов"
    recap = "А вот и результаты остальных матчей вторника в Лиге чемпионов, сенсации игрового дня"
    club = "В руководстве «Галатасарая» оценили влияние Батракова на результаты клуба в этом сезоне"
    assert stale_reason(live, 0.4) == ""
    assert stale_reason(live, 0.6) == "result"
    assert stale_reason(live, 8) == "result"
    assert stale_reason("Хапоэль в шоке от такого быстрого гола", 0.4) == ""
    assert stale_reason("Эхатор сразу вывел «Ювентус» вперёд", 17) == "result"
    assert stale_reason("После долгого просмотра VAR гол Османа засчитали", 15) == "result"
    assert stale_reason("Матч 2:1 закончился только что", 0.3) == ""
    assert stale_reason("Матч 2:1 закончился ночью", 10) == "score"
    assert stale_reason(recap) == "result"
    assert stale_reason("Ничья в Бирмингеме. Пачо в концовке спас «ПСЖ»") == "result"
    assert stale_reason("«Бавария» пропустила пять от «Славии» дома в Лиге чемпионов") == "result"
    assert stale_reason("«ПСЖ» спасается в матче с «Астон Виллой» после единственного удара") == "result"
    assert stale_reason("Мэйсон Маунт забил в Лиге чемпионов впервые за четыре года") == "result"
    assert stale_reason("2-й гол Фермина в этой ЛЧ. Барселона открывает счет на Камп Ноу") == "result"
    assert stale_reason(club) == ""


def test_live_score_stays_in_the_feed_and_overnight_recap_does_not():
    import inspect

    from newsagent.tg_sources import cached_channel

    live = "«Барселона» открывает счет: Фермин забил гол на 12-й минуте домашнего матча Лиги чемпионов<br/>Каталонцы ведут на Камп Ноу"
    recap = "А вот и результаты остальных матчей вторника в Лиге чемпионов<br/>Сенсации игрового дня собрали в одном посте"
    channel_key = next(iter(inspect.signature(cached_channel).parameters))
    items, _errors, skipped = collect_channels(
        [{channel_key: "goaltime2026", "weight": 8}],
        NOW,
        24,
        loader=lambda channel, since: parse_preview(
            page(
                message(channel, 1, live, hours_ago=0.4),
                message(channel, 2, recap, hours_ago=12),
            )
        ),
    )
    assert [item["url"] for item in items] == ["https://t.me/goaltime2026/1"]
    assert skipped.get("result") == 1


def test_scores_results_and_tonight_previews_are_stale():
    assert stale_reason("«Барсу» массово тролят после 6:1 с «Алавесом»") == "score"
    assert stale_reason("«Ливерпуль» разгромил «Вест Хэм» на «Энфилде»") == "result"
    assert stale_reason("«Ливерпуль» разгромил «Вест Хэм» на «Энфилде»", 0.2) == ""
    cup = "«Ливерпуль» вышел в полуфинал Кубка английской лиги\nПобеда позволила мерсисайдцам прервать серию из трех матчей без побед."
    assert stale_reason(cup, 0.2) == ""
    assert stale_reason(cup, 2) == "result"
    assert stale_reason(cup) == "result"
    real = "«Реал» вышел в 1/8 финала Кубка Испании. У Мбаппе, Джуда и Гюлера был выходной."
    assert stale_reason(real, 0.2) == ""
    assert stale_reason(real, 12) == "result"
    assert stale_reason("«Реал» оформил выход в 1/8 Кубка Испании", 12) == "result"
    assert stale_reason("«Реал» прошёл в 1/16 финала Кубка Испании", 3) == "result"
    assert stale_reason("«Реал» отправился в 1/32 Кубка Испании", 5) == "result"
    assert stale_reason("«Атлетико» вылетел из Кубка Испании", 4) == "result"
    assert stale_reason("«Реал» гарантировал себе место в 1/8, минуя стыки", 8) == "result"
    assert stale_reason("Волевая победа над «Авилой» со счётом 3-1", 6) == "result"
    assert stale_reason("В 1/8 Кубка Испании «Реалу» досталась «Европа»", 12) == ""
    assert stale_reason("В 1/32 Кубка «Барсе» достался клуб из четвёртого дивизиона", 9) == ""
    assert stale_reason("Щенсный вышел в основу «Барселоны» на тренировке", 6) == ""
    assert stale_reason("Игрок вышел в аренду до конца сезона", 6) == ""
    assert stale_reason("Защитник вылетел из состава на завтрашнюю тренировку", 6) == ""
    assert stale_reason("Если ПСЖ победит сегодня «Вильярреал», это станет 10-й победой подряд") == "today_match"
    assert stale_reason("Матч начнётся в 22:00, сбор команды в 19:30") == ""
    assert stale_reason("Арсенал — 68,2%, Сити — 18,9% по версии суперкомпьютера") == ""


def test_old_fixture_preview_and_broadcast_replay_are_not_news():
    arsenal = "«Арсенал» и «Реал» готовятся к главному матчу вечера\nСтартовые составы уже известны"
    lineup = "Винисиус начнёт матч с «Арсеналом» на скамейке запасных"
    replay = "Весь чемпионат мира начнут повторять завтра\nВ повторе — Месси и Испания"
    assert stale_reason(arsenal, 20) == "preview"
    assert stale_reason(lineup, 18) == "preview"
    assert stale_reason(arsenal, 0.4) == ""
    assert stale_reason(arsenal, 1) == "preview"
    assert stale_reason(replay, 1) == "replay"
    # 21:00 МСК предыдущих суток, даже если до выпуска прошло меньше получаса.
    evening = datetime(2026, 11, 2, 18, tzinfo=timezone.utc)
    assert stale_reason(arsenal, 4, published=evening, now=NOW) == "preview"


def test_collect_keeps_fresh_news_and_skips_ads_scores_old_and_cross_channel_duplicates():
    death_a = "В возрасте 30 лет ушёл из жизни игрок «Тенерифе» Хесус де Мигель.<br/>Футболист столкнулся с вратарём во время матча, ночью Хесус скончался в больнице."
    death_b = "В ИСПАНИИ У ФУТБОЛИСТА ОСТАНОВИЛОСЬ СЕРДЦЕ!<br/>Вратарь «Андорры» ударил коленом в грудь нападающего Хесуса де Мигеля из «Тенерифе»."
    pages = {
        "nakorotke1": page(
            message("nakorotke1", 10, death_a, hours_ago=2),
            message("nakorotke1", 11, "«Барсу» массово тролят после 6:1 с «Алавесом»<br/>Соцсети завалили гифками с игроками «Барселоны»", hours_ago=3),
            message("nakorotke1", 12, "ЭКСПРЕСС НА 4 МАТЧА — КЭФФ 20.24<br/>Барселона - Астон Вилла", hours_ago=1),
        ),
        "tutoffside": page(
            message("tutoffside", 20, death_b, hours_ago=1),
            message("tutoffside", 21, "«Реал Мадрид» продлил контракт с Винисиусом до 2030 года<br/>Новое соглашение подписано в понедельник", hours_ago=30),
            message("tutoffside", 22, "Флик не рассчитывает на Гави в матче с «Реалом» из-за травмы колена<br/>Полузащитник «Барселоны» пропустит месяц", hours_ago=4, forwarded=True),
            message("tutoffside", 23, "Анчелотти сам решает, кого вызывать в сборную, — «Барселона» недовольна<br/>Рафинья получил три последние травмы в сборной", hours_ago=5, photo=False),
        ),
    }

    def loader(username, since):
        return fetch_channel(username, since, fetch=lambda name, before: pages[name] if before is None else page())

    channels = [{"username": "nakorotke1", "weight": 8}, {"username": "tutoffside", "weight": 8}]
    items, errors, skipped = collect_channels(channels, NOW, 24, loader=loader)
    assert errors == []
    assert len(items) == 1
    story = items[0]
    assert story["source_kind"] == "telegram"
    assert story["url"] in {"https://t.me/nakorotke1/10", "https://t.me/tutoffside/20"}
    assert story["image_urls"]
    assert skipped == {"score": 1, "ad": 1, "forwarded": 1, "no_image": 1}


def test_la_liga_transfer_teaser_is_dropped_at_scout():
    body = (
        "Самые дорогие трансферы в истории клубов, которые играли в Ла Лиге.<br/>"
        "(В учет идёт только 1 игрок от каждого клуба)<br/>"
        "Кто был самым провальным?<br/>— Дембеле"
    )
    items, _errors, skipped = collect_channels(
        [{"username": "tutoffside", "weight": 8}],
        NOW,
        24,
        loader=lambda username, since: parse_preview(page(message(username, 5835, body))),
    )
    assert items == []
    assert skipped.get("list_no_names") == 1


def test_clubs_from_the_title_lead_the_list_for_title_badges():
    body = (
        "Суперкомпьютер не видит конкурентов «Арсеналу» в гонке за чемпионство АПЛ<br/>"
        "1. Арсенал - 68,2%<br/>2. Сити - 18,9%<br/>6. Борнмут - 0,4%<br/>9. Тоттенхэм - 0,1%"
    )
    items, _errors, _skipped = collect_channels(
        [{"username": "goaltime2026", "weight": 8}],
        NOW,
        24,
        loader=lambda username, since: parse_preview(page(message(username, 1, body))),
    )
    assert items[0]["clubs"] == ["arsenal"]


def test_slots_get_the_latest_post_of_each_channel_first():
    texts = {
        1: "«Реал Мадрид» продлил контракт с Вальверде до 2030 года<br/>Уругваец подписал соглашение в понедельник",
        2: "«Ливерпуль» интересуется Гвиоль из «Манчестер Сити»<br/>Хорват оценивается в 80 млн евро",
        3: "«Барселона» ищет замену Левандовски летом<br/>Клуб рассматривает трёх нападающих",
        4: "«Ювентус» уволит Тудора после зимнего перерыва<br/>Руководство недовольно игрой команды",
        5: "«Бавария» хочет продлить Мусиалу до 2031 года<br/>Переговоры с агентом идут вторую неделю",
    }

    def news(channel, post_id, hours_ago):
        return message(channel, post_id, texts[post_id], hours_ago=hours_ago)

    pages = {
        "goaltime2026": page(news("goaltime2026", 1, 1), news("goaltime2026", 2, 3)),
        "nakorotke1": page(news("nakorotke1", 3, 2), news("nakorotke1", 4, 9)),
        "tutoffside": page(news("tutoffside", 5, 6)),
    }
    channels = [{"username": name, "weight": 8} for name in pages]
    items, _errors, _skipped = collect_channels(
        channels, NOW, 24, loader=lambda username, since: parse_preview(pages[username])
    )
    order = sorted(items, key=lambda row: row["score"], reverse=True)
    assert [row["url"].rsplit("/", 2)[-2] for row in order] == [
        "goaltime2026",
        "nakorotke1",
        "tutoffside",
        "goaltime2026",
        "nakorotke1",
    ]
    assert [row["age_hours"] for row in order] == [1, 2, 6, 3, 9]


def test_fetch_channel_pages_back_until_the_window_is_covered():
    calls = []
    first = page(*[message("goaltime2026", post_id, "Новость", hours_ago=1) for post_id in (40, 41)])
    second = page(message("goaltime2026", 30, "Старая новость", hours_ago=40))

    def fetch(name, before):
        calls.append(before)
        return first if before is None else second

    rows = fetch_channel("goaltime2026", NOW - timedelta(hours=24), fetch=fetch)
    assert calls == [None, 40]
    assert [row["id"] for row in rows] == [30, 40, 41]
