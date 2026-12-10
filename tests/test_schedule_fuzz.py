"""Случайные дни с рекламой: утро, вебхуки в разное время, перенос отложки — инварианты сетки."""
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from newsagent.replan import replan_pending
from newsagent.schedule import _normalize_ads, batch_slots, in_blackout, overwrite_slots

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
        assert sum(1 for reason in posts.values() if reason == "regular") >= 4
        if not ads:
            assert [reason for reason in posts.values()] == ["regular"] * 4
