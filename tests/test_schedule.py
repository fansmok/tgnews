from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from newsagent import schedule
from newsagent.profiles import grid_from
from newsagent.schedule import (
    baseline_slots,
    batch_slots,
    day_slots,
    delivery_mode,
    next_prepare_at,
    next_publish,
    prepare_wakes,
    regular_slot_window,
    slots_due,
)
from newsagent.replan import replan_pending

MSK = ZoneInfo("Europe/Moscow")
DAY = date(2026, 10, 22)


DAILY_REGULAR_POSTS = 4


@pytest.fixture(autouse=True)
def manual_windows(monkeypatch):
    """Регрессии исходного ручного расписания, которое остаётся у отдельных каналов."""
    grid = grid_from(["10:00", "13:30-14:30", "16:30-17:30", "19:30-20:30"])
    monkeypatch.setattr(schedule, "AUTO_END", None)
    monkeypatch.setattr(schedule, "OPENING_AT", schedule.time(10))
    monkeypatch.setattr(schedule, "POST_BANDS", grid["bands"])


def at(hour: int, minute: int, day: int = 22, kind: str = "regular") -> dict:
    dt = datetime(2026, 10, day, hour, minute, tzinfo=MSK)
    return {"time": dt, "kind": kind}


def labels(slots):
    return [item.strftime("%H:%M") for item, _reason in slots]


def test_baseline_day_without_ads_has_four_windows():
    slots = day_slots(DAY, [])
    assert len(slots) == DAILY_REGULAR_POSTS
    assert all(reason == "regular" for _item, reason in slots)
    moments = [item for item, _ in slots]
    assert moments == sorted(moments)
    for moment in moments:
        assert regular_slot_window(DAY, moment) is not None
        assert moment.hour <= 22 or (moment.hour == 22 and moment.minute <= 30)
    first = moments[0]
    assert (first.hour, first.minute) == (10, 0)
    assert (moments[1].hour, moments[1].minute) >= (13, 30)
    assert (moments[1].hour, moments[1].minute) <= (14, 30)
    assert (moments[2].hour, moments[2].minute) >= (16, 30)
    assert (moments[3].hour, moments[3].minute) >= (19, 30)
    assert (moments[3].hour, moments[3].minute) <= (20, 30)


def test_baseline_is_stable_for_the_same_day():
    first = baseline_slots(DAY)
    second = baseline_slots(DAY)
    assert first == second
    assert len(first) == DAILY_REGULAR_POSTS


def test_one_ad_adds_two_overwrites_and_keeps_morning_baseline():
    ads = [at(11, 0)]
    slots = day_slots(DAY, ads)
    reasons = {item.strftime("%H:%M"): reason for item, reason in slots}
    assert reasons.get("12:00") == "ad_overwrite"
    assert reasons.get("12:30") == "ad_overwrite"
    assert "11:00" not in reasons
    assert "11:30" not in reasons
    regulars = [item for item, reason in slots if reason == "regular"]
    assert all(not (item.hour == 11) for item in regulars)


def test_two_ads_expand_with_overwrites():
    slots = day_slots(DAY, [at(13, 0), at(15, 0)])
    overwrite_times = [item for item, reason in slots if reason == "ad_overwrite"]
    assert len(overwrite_times) == 4
    assert labels(slots)[0] == baseline_slots(DAY)[0].strftime("%H:%M")


def test_broadcast_ad_timing():
    slots = day_slots(DAY, [at(21, 40, kind="broadcast")])
    reasons = {item.strftime("%H:%M"): reason for item, reason in slots}
    assert reasons["21:55"] == "broadcast_overwrite"
    assert reasons["22:10"] == "broadcast_overwrite"
    assert reasons["23:10"] == "broadcast_overwrite"


def test_first_post_is_at_10_and_prepares_from_0930():
    target = baseline_slots(DAY)[0]
    assert (target.hour, target.minute) == (10, 0)
    too_early = datetime(DAY.year, DAY.month, DAY.day, 9, 0, tzinfo=MSK)
    early = next_publish(too_early, [], set())
    assert early is not None
    assert early["publish_at"] == target
    assert early["prepare"] is False
    opened = datetime(DAY.year, DAY.month, DAY.day, 9, 30, tzinfo=MSK)
    ready = next_publish(opened, [], set())
    assert ready is not None
    assert ready["publish_at"] == target
    assert ready["prepare"] is True


def test_prepare_true_inside_regular_band_even_before_target_minute():
    target = baseline_slots(DAY)[0]
    window = regular_slot_window(DAY, target)
    assert window is not None
    band_start, _band_end = window
    probe = band_start + timedelta(seconds=(target - band_start).total_seconds() // 2)
    plan = next_publish(probe, [], set())
    assert plan is not None
    assert plan["reason"] == "regular"
    assert plan["prepare"] is True


def test_during_ad_the_next_post_is_the_exact_overwrite():
    plan = next_publish(at(11, 10)["time"], [at(11, 0)], set())
    assert plan["publish_at"] == at(12, 0)["time"]
    assert plan["reason"] == "ad_overwrite"
    assert plan["prepare"] is True
    assert plan["in_blackout_now"] is True


def test_delivery_never_sends_inside_blackout():
    assert delivery_mode(at(11, 30)["time"], at(12, 0)["time"], "ad_overwrite", [at(11, 0)]) == "schedule"
    assert delivery_mode(at(11, 0)["time"], at(11, 0)["time"], "regular", [at(11, 0)]) == "abort_blackout"


def test_morning_batch_lists_all_four_future_slots():
    morning = datetime(DAY.year, DAY.month, DAY.day, 8, 30, tzinfo=MSK)
    slots = batch_slots(morning, [])
    assert len(slots) == 4
    assert [item["reason"] for item in slots] == ["regular"] * 4
    assert slots[0]["publish_at"] == datetime(DAY.year, DAY.month, DAY.day, 10, 0, tzinfo=MSK)
    assert slots[-1]["publish_at"].hour >= 19


def test_batch_does_not_start_before_morning():
    assert batch_slots(datetime(DAY.year, DAY.month, DAY.day, 7, 0, tzinfo=MSK), []) == []


def test_two_ads_fill_every_overwrite_in_one_batch():
    afternoon = datetime(DAY.year, DAY.month, DAY.day, 12, 0, tzinfo=MSK)
    slots = batch_slots(afternoon, [at(13, 0), at(15, 0)])
    overwrites = [item for item in slots if item["reason"] == "ad_overwrite"]
    assert len(overwrites) == 4
    taken = {overwrites[0]["publish_at"], overwrites[1]["publish_at"]}
    rest = batch_slots(afternoon, [at(13, 0), at(15, 0)], taken)
    assert len([item for item in rest if item["reason"] == "ad_overwrite"]) == 2


def test_evening_ad_keeps_standing_day_posts_and_adds_two_after_the_hour():
    now = datetime(DAY.year, DAY.month, DAY.day, 18, 0, tzinfo=MSK)
    standing = set(baseline_slots(DAY))
    ad = [at(22, 0)]
    fresh = batch_slots(now, ad, standing)
    assert [(item["publish_at"].strftime("%H:%M"), item["reason"]) for item in fresh] == [
        ("23:00", "ad_overwrite"),
        ("23:30", "ad_overwrite"),
    ]
    scheduled = [
        {"publish_at": moment, "status": "scheduled", "message_id": str(index), "run_id": f"R-{index}"}
        for index, moment in enumerate(sorted(standing))
    ]
    assert replan_pending(scheduled, ad, standing, now, lambda row, new: (True, "")) == []


def test_blocked_post_moves_to_the_next_free_minute():
    now = datetime(DAY.year, DAY.month, DAY.day, 12, 10, tzinfo=MSK)
    blocked = datetime(DAY.year, DAY.month, DAY.day, 13, 40, tzinfo=MSK)
    kept = datetime(DAY.year, DAY.month, DAY.day, 19, 40, tzinfo=MSK)
    pending = [
        {"publish_at": blocked, "status": "scheduled", "message_id": "10", "run_id": "R-old"},
        {"publish_at": kept, "status": "scheduled", "message_id": "11", "run_id": "R-keep"},
    ]
    plan = replan_pending(pending, [at(13, 0)], {blocked, kept}, now, lambda row, new: (True, ""))
    assert len(plan) == 1
    assert plan[0]["status"] == "moved"
    assert plan[0]["from"] == blocked
    assert plan[0]["to"] not in {at(14, 0)["time"], at(14, 30)["time"]}
    assert plan[0]["run_id"] == "R-old"


def test_future_regular_post_is_scheduled():
    assert delivery_mode(at(8, 30)["time"], at(9, 40)["time"], "regular", []) == "schedule"


def test_ad_on_10_moves_the_opening_post_earlier():
    slots = day_slots(DAY, [at(10, 0)])
    daytime = [(moment, reason) for moment, reason in slots if (moment.hour, moment.minute) >= (8, 0)]
    assert daytime[0] == (datetime(DAY.year, DAY.month, DAY.day, 9, 15, tzinfo=MSK), "regular")
    reasons = {moment.strftime("%H:%M"): reason for moment, reason in slots}
    assert reasons["11:00"] == "ad_overwrite"
    assert reasons["11:30"] == "ad_overwrite"


def test_ads_at_any_later_hour_leave_the_news_at_10():
    ten = (datetime(DAY.year, DAY.month, DAY.day, 10, 0, tzinfo=MSK), "regular")
    for hour, minute in ((11, 0), (12, 10), (15, 40), (18, 5), (21, 20)):
        assert day_slots(DAY, [at(hour, minute)])[0] == ten
    close = day_slots(DAY, [at(10, 20)])
    assert close[0][1] == "regular"
    assert close[0][0] == datetime(DAY.year, DAY.month, DAY.day, 9, 35, tzinfo=MSK)
    assert close[0][0] < at(10, 20)["time"]


def test_early_morning_ad_still_opens_the_day_with_a_regular_post():
    slots = day_slots(DAY, [at(9, 0)])
    first_at, first_reason = slots[0]
    assert first_reason == "regular"
    assert first_at == datetime(DAY.year, DAY.month, DAY.day, 8, 15, tzinfo=MSK)
    assert first_at < at(9, 0)["time"]


def test_two_morning_ads_keep_the_evening_windows():
    morning = datetime(DAY.year, DAY.month, DAY.day, 8, 30, tzinfo=MSK)
    slots = batch_slots(morning, [at(10, 0), at(12, 0)])
    reasons = [(item["publish_at"].strftime("%H:%M"), item["reason"]) for item in slots]
    assert [row for row in reasons if row[1] == "ad_overwrite"] == [
        ("11:00", "ad_overwrite"),
        ("11:30", "ad_overwrite"),
        ("13:00", "ad_overwrite"),
        ("13:30", "ad_overwrite"),
    ]
    evening = [item for item in slots if item["reason"] == "regular" and item["publish_at"].hour >= 16]
    assert len(evening) == 2


def test_regular_post_shifts_inside_its_window_before_an_ad():
    slots = day_slots(DAY, [at(15, 0)])
    window = [moment for moment, reason in slots if reason == "regular" and 13 <= moment.hour <= 14]
    assert len(window) == 1
    assert at(13, 30)["time"] <= window[0] <= at(14, 15)["time"]


def test_cover_time_from_the_post_sets_pause_and_overwrites():
    ad = {"time": at(17, 0)["time"], "kind": "regular", "cover": at(18, 30)["time"].isoformat()}
    reasons = {moment.strftime("%H:%M"): reason for moment, reason in day_slots(DAY, [ad])}
    assert reasons["18:30"] == "ad_overwrite"
    assert reasons["19:00"] == "ad_overwrite"
    assert "18:00" not in reasons


def test_broadcast_with_top_minutes():
    ad = {"time": at(23, 0)["time"], "kind": "broadcast", "hold_min": 20}
    labels_ = [moment.strftime("%H:%M") for moment, reason in day_slots(DAY, [ad]) if reason == "broadcast_overwrite"]
    assert labels_ == ["23:20", "23:35", "00:30"]


def test_evening_run_prepares_overwrites_for_the_night_ad():
    evening = datetime(DAY.year, DAY.month, DAY.day, 22, 15, tzinfo=MSK)
    night_ad = {"time": datetime(DAY.year, DAY.month, 23, 0, 20, tzinfo=MSK), "kind": "broadcast", "hold_min": 20}
    slots = batch_slots(evening, [night_ad], set(baseline_slots(DAY)))
    assert [item["publish_at"].strftime("%d %H:%M") for item in slots] == ["23 00:40", "23 00:55", "23 01:50"]


def test_new_ad_does_not_add_a_second_post_to_a_filled_window():
    standing = set(baseline_slots(DAY))
    second = sorted(standing)[1]
    ad_time = second + timedelta(minutes=40)
    noon = datetime(DAY.year, DAY.month, DAY.day, 12, 0, tzinfo=MSK)
    fresh = batch_slots(noon, [{"time": ad_time, "kind": "regular"}], standing)
    assert all(item["reason"] == "ad_overwrite" for item in fresh)
    assert [item["publish_at"] for item in fresh] == [ad_time + timedelta(hours=1), ad_time + timedelta(minutes=90)]


def test_passed_overwrite_is_not_refilled_by_a_later_webhook():
    """Реклама в 16:00 даёт перебития 17:00 и 17:30. Вебхук в 17:03 не выпускает 17:00 ещё раз."""
    now = datetime(DAY.year, DAY.month, DAY.day, 17, 3, tzinfo=MSK)
    times = [item["publish_at"].strftime("%H:%M") for item in batch_slots(now, [at(16, 0)], set())]
    assert "17:00" not in times
    assert "17:30" in times


def test_live_send_refuses_a_passed_minute_and_a_recent_neighbor():
    from newsagent.schedule import immediate_send_block

    late = datetime(DAY.year, DAY.month, DAY.day, 17, 3, tzinfo=MSK)
    assert immediate_send_block(late, at(17, 0)["time"]) == "abort_too_late"
    assert immediate_send_block(late, at(17, 30)["time"]) == ""
    on_time = at(17, 0)["time"] + timedelta(seconds=5)
    assert immediate_send_block(on_time, at(17, 0)["time"], [at(16, 50)["time"]]) == "abort_too_close"
    assert immediate_send_block(on_time, at(17, 0)["time"], [at(16, 40)["time"]]) == ""


def test_two_ads_keep_four_regulars_and_their_overwrites():
    day = date(2026, 12, 10)
    ads = [
        {"time": datetime(2026, 12, 10, 14, 0, tzinfo=MSK), "kind": "regular"},
        {"time": datetime(2026, 12, 10, 15, 30, tzinfo=MSK), "kind": "regular"},
    ]
    slots = day_slots(day, ads)
    regulars = [moment for moment, reason in slots if reason == "regular"]
    overs = [moment for moment, reason in slots if reason == "ad_overwrite"]
    assert len(regulars) == DAILY_REGULAR_POSTS
    assert len(overs) == 4
    assert len({moment.replace(second=0, microsecond=0) for moment, _reason in slots}) == len(slots)


def test_early_opening_stays_in_the_morning_batch():
    morning = datetime(DAY.year, DAY.month, DAY.day, 8, 30, tzinfo=MSK)
    slots = batch_slots(morning, [at(9, 0)])
    regulars = [item for item in slots if item["reason"] == "regular"]
    assert len(regulars) == DAILY_REGULAR_POSTS
    assert any(item["publish_at"] == datetime(DAY.year, DAY.month, DAY.day, 8, 15, tzinfo=MSK) for item in regulars)
    assert any(item["reason"] == "ad_overwrite" for item in slots)


def test_occupied_slot_moves_forward():
    plan = next_publish(at(11, 10)["time"], [at(11, 0)], {at(12, 0)["time"]})
    assert plan["publish_at"] == at(12, 30)["time"]
    assert plan["reason"] == "ad_overwrite"


def test_morning_prepares_only_the_opening_post():
    morning = datetime(DAY.year, DAY.month, DAY.day, 8, 30, tzinfo=MSK)
    pending = batch_slots(morning, [])
    due = slots_due(morning, pending, [])
    assert len(pending) == 4
    assert [item["publish_at"] for item in due] == [datetime(DAY.year, DAY.month, DAY.day, 10, 0, tzinfo=MSK)]
    assert due[0]["reason"] == "regular"
    later = next_prepare_at(morning, pending, [])
    assert later == baseline_slots(DAY)[1] - timedelta(minutes=30)
    assert prepare_wakes(morning, pending, []) == [item - timedelta(minutes=30) for item in baseline_slots(DAY)[1:]]


def test_later_regular_is_prepared_thirty_minutes_ahead():
    slots = baseline_slots(DAY)
    occupied = {slots[0]}
    second = slots[1]
    early = second - timedelta(minutes=45)
    pending = batch_slots(early, [], occupied)
    assert all(item["publish_at"] != second for item in slots_due(early, pending, []))
    assert next_prepare_at(early, pending, []) == second - timedelta(minutes=30)
    ready = second - timedelta(minutes=30)
    pending = batch_slots(ready, [], occupied)
    assert [item["publish_at"] for item in slots_due(ready, pending, [])] == [second]


def test_morning_leaves_a_later_ad_on_the_timetable():
    morning = datetime(DAY.year, DAY.month, DAY.day, 8, 30, tzinfo=MSK)
    ads = [at(15, 0)]
    pending = batch_slots(morning, ads)
    due = slots_due(morning, pending, ads)
    assert [item["reason"] for item in due] == ["regular"]
    assert due[0]["publish_at"] == datetime(DAY.year, DAY.month, DAY.day, 10, 0, tzinfo=MSK)
    assert any(item["reason"] == "ad_overwrite" for item in pending)
    second = next(item["publish_at"] for item in pending if item["reason"] == "regular" and item is not due[0])
    assert next_prepare_at(morning, pending, ads) == min(second - timedelta(minutes=30), at(14, 30)["time"])


def test_ad_overwrites_start_thirty_minutes_before_the_ad():
    standing = set(baseline_slots(DAY))
    ads = [at(22, 0)]
    early = datetime(DAY.year, DAY.month, DAY.day, 18, 0, tzinfo=MSK)
    pending = batch_slots(early, ads, standing)
    assert slots_due(early, pending, ads) == []
    assert next_prepare_at(early, pending, ads) == datetime(DAY.year, DAY.month, DAY.day, 21, 30, tzinfo=MSK)
    hot = datetime(DAY.year, DAY.month, DAY.day, 21, 30, tzinfo=MSK)
    pending = batch_slots(hot, ads, standing)
    assert [item["publish_at"].strftime("%H:%M") for item in slots_due(hot, pending, ads)] == ["23:00", "23:30"]


def test_broadcast_breaks_start_with_the_ad():
    standing = set(baseline_slots(DAY))
    ads = [at(21, 40, kind="broadcast")]
    early = datetime(DAY.year, DAY.month, DAY.day, 21, 0, tzinfo=MSK)
    pending = batch_slots(early, ads, standing)
    assert slots_due(early, pending, ads) == []
    hot = datetime(DAY.year, DAY.month, DAY.day, 21, 10, tzinfo=MSK)
    pending = batch_slots(hot, ads, standing)
    assert [item["publish_at"].strftime("%H:%M") for item in slots_due(hot, pending, ads)] == ["21:55", "22:10", "23:10"]


def test_opening_uses_last_safe_half_hour_when_45_minutes_do_not_fit():
    assert day_slots(DAY, [at(8, 30)])[0] == (at(8, 0)["time"], "regular")


def test_late_wake_only_opens_a_fresh_minute_in_the_same_window():
    from newsagent.schedule import recover_late_regulars

    regular = {"publish_at": at(14, 0)["time"], "reason": "regular"}
    now = at(14, 7)["time"]
    [fresh], skipped = recover_late_regulars(now, [regular], [], set())
    assert not skipped and fresh["publish_at"] == at(14, 15)["time"]
    assert recover_late_regulars(now, [regular], [at(14, 30)], set()) == ([], [regular["publish_at"]])
    assert recover_late_regulars(now, [regular], [], {at(14, 20)["time"]}) == ([], [regular["publish_at"]])
    assert recover_late_regulars(at(14, 29)["time"], [regular], [], set()) == ([], [regular["publish_at"]])


def test_next_publish_includes_the_previous_night():
    midnight = at(0, 0)["time"]
    plan = next_publish(midnight + timedelta(minutes=5), [{"time": midnight - timedelta(hours=1)}])
    assert plan["publish_at"] == midnight + timedelta(minutes=30)
    assert plan["reason"] == "ad_overwrite"


def test_single_slot_and_batch_prepare_at_the_same_ad_deadline():
    for kind in ("regular", "broadcast"):
        ads = [at(22, 0, kind=kind)]
        assert not next_publish(at(21, 29)["time"], ads)["prepare"]
        assert next_publish(at(21, 30)["time"], ads)["prepare"]
