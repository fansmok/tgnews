"""Проверки автоматической нормы независимо от числа в рабочем JSON."""
from datetime import datetime, time, timedelta

import pytest

from newsagent import schedule as s
from newsagent.profiles import automatic_grid


def at(hour, minute=0):
    return datetime(2026, 12, 25, hour, minute, tzinfo=s.MSK)


def configure(monkeypatch, count=12, start="10:00", end="22:30"):
    grid = automatic_grid({"daily_posts": count, "start": start, "end": end})
    monkeypatch.setattr(s, "POST_BANDS", grid["bands"])
    monkeypatch.setattr(s, "OPENING_AT", time.fromisoformat(start))
    monkeypatch.setattr(s, "AUTO_END", time.fromisoformat(end))
    monkeypatch.setattr(s, "DAILY_REGULAR_POSTS", count)


@pytest.mark.parametrize("count", [1, 4, 8, 12, 16, 24])
def test_edit_only_count(monkeypatch, count):
    configure(monkeypatch, count, "09:00", "21:00")
    pending = s.batch_slots(at(8), [])
    times = [row["publish_at"] for row in pending]
    assert len(times) == count and times[0] == at(9) and times[-1] <= at(21)
    assert all(b - a >= timedelta(minutes=15) for a, b in zip(times, times[1:]))
    assert len(s.prepare_wakes(at(8), pending, [])) == count - 1


@pytest.mark.parametrize("count,start,end", [
    (0, "10:00", "20:00"), (True, "10:00", "22:00"), (12, "20:00", "21:00"),
    (3, "07:00", "20:00"), (4, "12:00", "10:00"), (3, "10:01", "22:00"),
])
def test_invalid_grid(count, start, end):
    with pytest.raises(ValueError):
        automatic_grid({"daily_posts": count, "start": start, "end": end})


@pytest.mark.parametrize("ads", [[], [at(10)], [at(11), at(14), at(18)],
                                  [{"time": at(16), "kind": "broadcast"}, at(21)]])
def test_repeated_day_and_wakes(monkeypatch, ads):
    configure(monkeypatch)
    now = at(8)
    events = {}
    for _ in range(30):
        pending = s.batch_slots(now, ads, set(events))
        for row in s.slots_due(now, pending, ads):
            assert row["publish_at"] not in events and row["publish_at"] >= now
            events[row["publish_at"]] = row["reason"]
        wakes = s.prepare_wakes(now, pending, ads)
        if not wakes:
            break
        now = wakes[0]
    assert list(events.values()).count("regular") == 12
    assert {t: r for t, r in events.items() if r != "regular"} == s.overwrite_minutes(ads)
    times = sorted(events)
    assert all(b - a >= timedelta(minutes=15) for a, b in zip(times, times[1:]))
    assert all(not s.in_blackout(t, ads) for t in events)


def test_midday_increase_excludes_ads_and_counts_moves(monkeypatch):
    configure(monkeypatch)
    taken = {at(10), at(11), at(12), at(12, 30), at(17, 3)}
    pending = s.batch_slots(at(12, 40), [at(11)], taken)
    assert len(pending) == 10
    assert all(at(12, 55) <= row["publish_at"] <= at(22, 30) for row in pending)
    assert not s.batch_slots(at(13), [at(11)], taken | {row["publish_at"] for row in pending})
    assert not s.batch_slots(at(22, 45), [], set())
