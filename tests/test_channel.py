"""Канал читается из shared/channel.json, а не из зашитых путей и цветов."""

from datetime import time

from newsagent.channel import grid, file, footer, moment_hours, reference_image, topic
from newsagent.flux import build_prompt
from newsagent.schedule import DAILY_REGULAR_POSTS, OPENING_AT, POST_BANDS
from newsagent.tg_sources import MOMENT_HOURS


def test_channel_points_at_editable_files():
    assert topic() == "мировой клубный футбол"
    assert file("sources").name == "sources.json"
    assert file("editorial").name == "editorial-policy.md"
    assert file("voice").name == "voice.md"
    assert file("lexicon").name == "football_lexicon.json"
    assert reference_image().is_file()
    assert footer() == "GOL88.RU"


def test_prompt_and_grid_follow_the_channel_file():
    text = build_prompt(
        {"title": "Заголовок"},
        {"title": "Заголовок"},
        "main",
        {"quote": "", "score": "", "amount": ""},
    )
    assert "#0B5D28" in text
    assert "GOL88.RU" in text
    assert "#D4BA5B" in text
    assert OPENING_AT == time.fromisoformat(grid()["start"])
    assert len(POST_BANDS) == DAILY_REGULAR_POSTS == grid()["daily_posts"]
    assert MOMENT_HOURS == moment_hours() == 0.5
