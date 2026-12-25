"""Случайные дни с рекламой: утро, вебхуки в разное время, перенос отложки — инварианты сетки."""
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from newsagent.replan import replan_pending
from newsagent.schedule import DAILY_REGULAR_POSTS, _normalize_ads, batch_slots, in_blackout, overwrite_slots

MSK = ZoneInfo("Europe/Moscow")
DAY = datetime(2026, 12, 10, tzinfo=MSK)


def random_day(rng: random.Random) -> list[tuple[datetime, dict]]:
    ads = []
    for _ in range(rng.randint(0, 4)):
        moment = DAY.replace(hour=rng.randint(9, 23), minute=rng.choice([0, 10, 20, 30, 40, 50]))
        ad = {"time": moment.isoformat(), "kind": rng.choice(["regular", "regular", "regular", "broadcast"])}
        if rng.random() < 0.25:
            ad["hold_min"] = rng.choice([20, 30, 90])
        lo = DAY.replace(hour=8)
        span = max(0, int((moment - timedelta(minutes=10) - lo).total_seconds()))
        ads.append((lo + timedelta(seconds=rng.randint(0, span)), ad))
    return sorted(ads, key=lambda row: row[0])


def play(ads: list[tuple[datetime, dict]]) -> dict[datetime, str]:
    posts: dict[datetime, str] = {}
    known: list[dict] = []
    for moment, ad in [(DAY.replace(hour=8, minute=30), None), *ads]:
        if ad:
            known.append(ad)
        pending = [
            {"publish_at": slot, "status": "scheduled", "message_id": "1", "run_id": "r"}
            for slot in sorted(posts)
            if slot > moment + timedelta(seconds=60)
        ]

        def move(row, new):
            posts[new] = posts.pop(row["publish_at"])
            return True, ""

        replan_pending(pending, known, set(posts), moment, move)
        for slot in batch_slots(moment, known, set(posts)):
            posts[slot["publish_at"]] = slot["reason"]
    return posts


def test_random_days_keep_every_rule():
    rng = random.Random(20261210)
    for _ in range(300):
        ads = random_day(rng)
        posts = play(ads)
        every = [ad for _arrive, ad in ads]
        assert not [slot for slot in posts if in_blackout(slot, every)], (ads, sorted(posts))
        for arrive, ad in ads:
            first, _reason = overwrite_slots(_normalize_ads([ad])[0])[0]
            if not in_blackout(first, every) and first >= arrive + timedelta(minutes=5):
                assert first in posts, (ads, sorted(posts), first)
        ordered = sorted(posts)
        assert all(b - a >= timedelta(minutes=15) for a, b in zip(ordered, ordered[1:])), (ads, ordered)
        assert sum(1 for reason in posts.values() if reason == "regular") >= DAILY_REGULAR_POSTS
        if not ads:
            assert [reason for reason in posts.values()] == ["regular"] * DAILY_REGULAR_POSTS


def test_coincident_ends_keep_every_post_and_the_right_preparation_time():
    from newsagent.schedule import prepare_wakes, slots_due

    ads = [{"time": DAY.replace(hour=20)}, {"time": DAY.replace(hour=20, minute=45), "kind": "broadcast"}]
    now = DAY.replace(hour=19, minute=30)
    pending = [slot for slot in batch_slots(now, ads) if slot["reason"] != "regular"]
    assert len(pending) == 5
    assert pending[0]["publish_at"] == DAY.replace(hour=21)
    assert [slot["reason"] for slot in slots_due(now, pending, ads)] == ["ad_overwrite"] * 2
    assert prepare_wakes(now, pending, ads) == [DAY.replace(hour=20, minute=15)]
    assert slots_due(DAY.replace(hour=20, minute=15), pending, ads) == pending


def test_night_and_day_share_the_same_reservations():
    from newsagent.schedule import overwrite_minutes

    tomorrow = DAY + timedelta(days=1)
    ads = [{"time": DAY.replace(hour=23)}, {"time": tomorrow.replace(minute=15), "kind": "broadcast"}]
    plan = overwrite_minutes(ads)
    assert len(plan) == 5
    assert plan[tomorrow.replace(minute=30)] == "broadcast_overwrite"
    for now in (DAY.replace(hour=22), tomorrow):
        slots = {s["publish_at"]: s["reason"] for s in batch_slots(now, ads)}
        assert {t: reason for t, reason in slots.items() if reason != "regular"} == plan
        assert all(t.date() == DAY.date() for t in slots if t not in plan)
    taken = {tomorrow.replace(minute=30, second=3)}
    assert all(s["publish_at"] != tomorrow.replace(minute=30) for s in batch_slots(tomorrow, ads, taken))


def test_random_overlapping_and_overnight_ads_preserve_counts_and_spacing():
    from newsagent.schedule import overwrite_minutes

    rng = random.Random(778)
    for _ in range(250):
        ads = [{"time": DAY + timedelta(minutes=m), "kind": rng.choice(["regular", "broadcast"]),
                "hold_min": rng.choice([10, 15, 45, 60, 90])}
               for m in rng.sample(range(20 * 60, 26 * 60, 5), rng.randint(1, 7))]
        plan = overwrite_minutes(ads)
        assert plan == overwrite_minutes(ads[::-1])
        assert len(plan) == sum(3 if ad["kind"] == "broadcast" else 2 for ad in ads)
        ordered = sorted(plan)
        assert not any(in_blackout(moment, ads) for moment in ordered)
        assert all(b - a >= timedelta(minutes=15) for a, b in zip(ordered, ordered[1:]))
