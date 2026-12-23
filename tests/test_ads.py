from datetime import datetime
from zoneinfo import ZoneInfo

from newsagent.ads import parse_ad_post, select_ad_entries, select_ads

MSK = ZoneInfo("Europe/Moscow")


def test_parses_the_channel_schedule_and_ignores_slot_names():
    text = "Реклама сегодня\n11:00\n15:00\n21:40 транса\n"
    posted = datetime(2026, 10, 22, 8, 0, tzinfo=MSK)
    parsed = parse_ad_post(text, posted)
    assert parsed is not None
    assert [item[11:16] for item in parsed["slots"]] == ["11:00", "15:00", "21:40"]
    assert parsed["cancelled"] is False


def test_cancel_post_clears_the_day():
    posted = datetime(2026, 10, 22, 9, 0, tzinfo=MSK)
    earlier = {
        "text": "Реклама сегодня\n11:00\n",
        "message_at": datetime(2026, 10, 22, 7, 0, tzinfo=MSK),
    }
    latest = {"text": "Реклама сегодня\nбез рекламы\n", "message_at": posted}
    assert select_ads([latest, earlier]) == []


def test_tonight_ad_that_mentions_tomorrow_morning_stays_tonight():
    text = (
        "❗️Еще будет сегодня ночная реклама\n\n"
        "Выход в 23:00 и топ до 09:00 утра завтрашнего дня :\n\n"
        "Соответственно завтра перекрываем эту рекламу в 09:00 утра"
    )
    parsed = parse_ad_post(text, datetime(2026, 12, 16, 18, 35, tzinfo=MSK))
    assert [item["time"] for item in parsed["items"]] == ["2026-12-16T23:00:00+03:00"]
    assert parsed["items"][0]["cover"] == "2026-12-17T09:00:00+03:00"


def test_tomorrow_header_uses_the_next_date():
    posted = datetime(2026, 10, 22, 18, 0, tzinfo=MSK)
    parsed = parse_ad_post("Реклама завтра\n10:30 слот\n", posted)
    assert parsed["slots"] == ["2026-10-23T10:30:00+03:00"]


def test_broadcast_and_dash_delimiters_are_recognized():
    text = "Реклама сегодня\n11-00\n21-40 трансляция\n"
    posted = datetime(2026, 10, 22, 8, 0, tzinfo=MSK)
    parsed = parse_ad_post(text, posted)
    assert parsed is not None
    assert [item[11:16] for item in parsed["slots"]] == ["11:00", "21:40"]
    items = parsed["items"]
    assert items[0]["kind"] == "regular"
    assert items[1]["kind"] == "broadcast"


def test_webhook_post_adds_to_the_older_channel_schedule():
    from newsagent.ads import combine_ad_messages, message_from_webhook

    posted = datetime(2026, 11, 6, 17, 30, tzinfo=MSK)
    channel = [{"text": "Реклама сегодня\n11:00\n", "message_at": datetime(2026, 11, 6, 8, 0, tzinfo=MSK)}]
    incoming = message_from_webhook(
        {"text": "Реклама сегодня\n18:40\n21-10 трансляция\n", "date": "2026-11-06T17:30:00+03:00"},
        posted,
    )
    assert incoming is not None
    assert incoming["message_at"].tzinfo is not None
    merged = combine_ad_messages(channel, [incoming])
    assert [item[11:16] for item in select_ads(merged)] == ["11:00", "18:40", "21:10"]
    via_unix = message_from_webhook(
        {"channel_post": {"text": "Реклама сегодня\n19:00\n", "date": int(posted.timestamp())}},
        posted,
    )
    assert via_unix["message_at"].astimezone(MSK) == posted


def test_channel_posts_keep_the_clock_time_and_ignore_grid_notes():
    posted = datetime(2026, 11, 6, 9, 0, tzinfo=MSK)
    samples = {
        "...20:45 \n\nВся сетка": "20:45",
        "Реклама сегодня \n\n20:00\n\nВся сетка": "20:00",
        "Реклама сегодня \n\n11:00 \n\nВся сетка": "11:00",
        "Реклама сегодня в этих каналах 👇 \n\nФутбол news \nЛа лига \nБарса \nРеал \n\n19:00": "19:00",
    }
    for text, clock in samples.items():
        parsed = parse_ad_post(text, posted)
        assert parsed is not None
        assert parsed["slots"] == [f"2026-11-06T{clock}:00+03:00"]
        assert parsed["items"][0]["kind"] == "regular"


def test_plain_time_is_moscow_and_broadcast_word_can_sit_on_the_next_line():
    posted = datetime(2026, 11, 6, 18, 0, tzinfo=MSK)
    regular = parse_ad_post("22:00\n", posted)
    assert regular is not None
    assert regular["slots"] == ["2026-11-06T22:00:00+03:00"]
    assert regular["items"][0]["kind"] == "regular"
    broadcast = parse_ad_post("22:00\nтрансляция\n", posted)
    assert broadcast is not None
    assert broadcast["items"][0]["kind"] == "broadcast"
    mixed = parse_ad_post("11:00\n22:00 трансляция\n", posted)
    assert [item["kind"] for item in mixed["items"]] == ["regular", "broadcast"]


def test_news_text_is_not_an_ad_schedule():
    text = "Реклама в футболе мешает\nМанчестер Сити выиграл 2:1"
    posted = datetime(2026, 10, 22, 12, 0, tzinfo=MSK)
    assert parse_ad_post(text, posted) is None


def msg(text, hour, minute=0, day=30, message_id=None):
    return {"text": text, "message_at": datetime(2026, 11, day, hour, minute, tzinfo=MSK), "message_id": message_id}


def test_separate_posts_of_one_day_add_up():
    messages = [
        msg("Реклама сегодня \n\n18:00\n\nВся сетка", 11, 50, message_id=921),
        msg("Реклама сегодня в каналах\n\nБОЛЬШОЙ\nСПОРТГРАММ\nСИЛОВОЙ \n\n13:00", 11, 50, message_id=922),
        msg("Реклама сегодня еще \n\n20:00\n\nВся сетка", 17, 54, message_id=923),
    ]
    assert [item["time"][11:16] for item in select_ad_entries(messages)] == ["13:00", "18:00", "20:00"]


def test_cancel_drops_only_earlier_posts_of_that_day():
    messages = [
        msg("Реклама сегодня\n13:00", 9),
        msg("Реклама сегодня\nбез рекламы", 10),
        msg("Реклама сегодня еще\n20:00", 15),
    ]
    assert [item["time"][11:16] for item in select_ad_entries(messages)] == ["20:00"]


def test_edited_post_replaces_its_old_version():
    messages = [msg("Реклама сегодня\n15:00", 9, message_id=5), msg("Реклама сегодня\n16:00", 9, 30, message_id=5)]
    assert [item["time"][11:16] for item in select_ad_entries(messages)] == ["16:00"]


def test_transa_in_header_with_top_minutes_and_night_time():
    parsed = parse_ad_post(
        "Реклама еще будет сегодня ТРАНСА\n\n23:00 - (топ 20 минут) \n00:20 - (топ 20 минут)",
        datetime(2026, 12, 2, 22, 15, tzinfo=MSK),
    )
    assert [(item["time"], item["kind"], item["hold_min"]) for item in parsed["items"]] == [
        ("2026-12-02T23:00:00+03:00", "broadcast", 20),
        ("2026-12-03T00:20:00+03:00", "broadcast", 20),
    ]


def test_explicit_cover_time_sets_the_pause():
    parsed = parse_ad_post(
        "По трансе сегодня \n\n22:40 первый пост (топ 15 мин) перекрываем в 22:55\n23:55 обнова (топ 15 мин) перекрываем в 00:10",
        datetime(2026, 11, 24, 18, 13, tzinfo=MSK),
    )
    assert [(item["time"][11:16], item["kind"], item["cover"]) for item in parsed["items"]] == [
        ("22:40", "broadcast", "2026-11-24T22:55:00+03:00"),
        ("23:55", "broadcast", "2026-11-25T00:10:00+03:00"),
    ]


def test_follow_up_note_extends_the_last_ad_of_the_day():
    messages = [
        msg("Реклама сегодня \n\n17:00\n\nВся сетка", 16, 36, day=28),
        msg("Там 1.5 часа топа ! Перекрываем в 18:30", 16, 37, day=28),
    ]
    [item] = select_ad_entries(messages)
    assert item["time"][11:16] == "17:00"
    assert item["cover"] == "2026-11-28T18:30:00+03:00"
    assert item["hold_min"] == 90


def test_free_form_times_are_read():
    posted = datetime(2026, 12, 5, 9, 0, tzinfo=MSK)
    samples = {
        "Реклама сегодня в 20:00\nВся сетка": ["20:00"],
        "Реклама сегодня\n15:00, 17:00 и 19:00": ["15:00", "17:00", "19:00"],
        "⏰ 20:00\nВся сетка": ["20:00"],
        "— 18:30\nВся сетка": ["18:30"],
        "Реклама сегодня\n**20:00**": ["20:00"],
    }
    for text, clocks in samples.items():
        assert [item["time"][11:16] for item in parse_ad_post(text, posted)["items"]] == clocks, text


def test_until_time_is_the_end_of_pause_not_a_new_ad():
    parsed = parse_ad_post("Реклама сегодня\n21:10 трансляция до 23:00", datetime(2026, 12, 5, 9, 0, tzinfo=MSK))
    [item] = parsed["items"]
    assert item["time"][11:16] == "21:10"
    assert item["cover"] == "2026-12-05T23:00:00+03:00"


def test_no_ads_elsewhere_does_not_cancel_a_listed_time():
    parsed = parse_ad_post("Реклама сегодня\n\n20:00\n\nВся сетка\n\nбез рекламы на других", datetime(2026, 12, 5, 9, 0, tzinfo=MSK))
    assert parsed["cancelled"] is False
    assert parsed["slots"] == ["2026-12-05T20:00:00+03:00"]


def test_dotted_time_in_the_head_is_not_a_date():
    parsed = parse_ad_post("20.45\nВся сетка", datetime(2026, 11, 6, 9, 0, tzinfo=MSK))
    assert parsed["slots"] == ["2026-11-06T20:45:00+03:00"]


def test_transfer_news_is_not_a_broadcast():
    for text in ("20:00 трансфер", "Трансферы недели\n20:00", "20:00 транспорт"):
        assert select_ad_entries([msg(text, 9)])[0]["kind"] == "regular"


def test_multiline_and_inline_covers_belong_to_their_own_start():
    for text in ("20:00\nПерекрываем в 21:20\n22:00", "20:00 до 21:20, 22:00", "20:00 перекрываем в 21:20 и 22:00"):
        first, second = select_ad_entries([msg(text, 9)])
        assert first["cover"][11:16] == "21:20"
        assert "cover" not in second and second["time"][11:16] == "22:00"


def test_standalone_modifiers_and_clock_rollover():
    assert select_ad_entries([msg("20:00", 9), msg("Там 1,5 часа топа!", 11)])[0]["hold_min"] == 90
    assert select_ad_entries([msg("23:00", 20), msg("до 00:25", 21)])[0]["cover"] == "2026-12-01T00:25:00+03:00"
    for date in ("01.01", "01.01.2027", "01/01/27"):
        parsed = parse_ad_post(f"{date}\n20:00", datetime(2026, 12, 31, 20, tzinfo=MSK))
        assert parsed["slots"] == ["2027-01-01T20:00:00+03:00"]
    assert parse_ad_post("20.10", msg("", 9)["message_at"])["slots"][0][11:16] == "20:10"


def test_cache_edits_cancel_and_late_replays():
    original = [msg("15:00", 8, message_id=7), msg("18:00", 10, message_id=8)]
    cached = select_ad_entries(original, keep_source=True)
    edit = msg("16:00", 11, message_id="7")
    updated = select_ad_entries([edit], initial=cached, keep_source=True)
    assert [item["time"][11:16] for item in updated] == ["16:00", "18:00"]
    assert select_ad_entries(original, initial=updated, keep_source=True) == updated
    assert select_ads([*original, edit]) == [item["time"] for item in updated]
    assert select_ad_entries([msg("отмена рекламы", 12)], initial=updated) == []
    assert select_ad_entries([msg("без рекламы", 9)], initial=updated, keep_source=True) == updated
    assert len(select_ads([msg("20:00", 9, day=29), msg("20:00", 9)])) == 2


def test_each_inline_placement_has_its_own_type_and_hold():
    regular, live = select_ad_entries([msg("20:00 топ 45 минут, 22:00 трансляция топ 20 мин", 10)])
    assert regular["kind"] == "regular" and regular["hold_min"] == 45
    assert live["kind"] == "broadcast" and live["hold_min"] == 20
    [regular] = select_ad_entries([msg("Реклама\n05.12\n20:00 до 21.10", 9)])
    assert regular["cover"] == "2026-12-05T21:10:00+03:00"


def test_same_second_cancellation_uses_telegram_message_order():
    start, cancel = msg("18:00,20:00", 9, message_id="8"), msg("без рекламы", 9, message_id=9)
    assert len(select_ads([start])) == 2
    assert select_ads([cancel, start]) == []
