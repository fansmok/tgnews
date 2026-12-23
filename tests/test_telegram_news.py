import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from newsagent.channels import normalize_messages, parse_public_html, parse_views
from newsagent.feeds import apply_views, dedupe_batch
from newsagent.lexicon import load_lexicon
from newsagent.telegram_news import clean_post, post_to_item

_spec = importlib.util.spec_from_file_location("fetch_news", Path(__file__).resolve().parents[1] / "scripts" / "fetch_news.py")
fetch_news = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch_news)

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
SOURCE = {"id": "tg-sportsru", "kind": "telegram", "weight": 10, "lang": "ru"}

HTML = """
<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="sportsru/1234">
    <div class="tgme_widget_message_reply"><div class="js-message_reply_text">Старый пост про Спартак</div></div>
    <a class="tgme_widget_message_photo_wrap" style="width:800px;background-image:url('https://cdn.t.me/photo.jpg')"></a>
    <div class="tgme_widget_message_text js-message_text">Ямаль травмировал бедро и пропустит Эль Класико<br/>Барселона сообщила о сроках.</div>
    <span class="tgme_widget_message_views">24.4K</span>
    <a class="tgme_widget_message_date"><time datetime="2026-12-04T11:00:00+00:00"></time></a>
  </div>
</div>
"""


def test_public_post_keeps_id_photo_views_and_drops_reply_text():
    [post] = parse_public_html(HTML)
    assert post["message_id"] == 1234
    assert post["photos"] == ["https://cdn.t.me/photo.jpg"]
    assert post["views"] == 24400
    assert "Спартак" not in post["text"]
    assert parse_views("1.2M") == 1_200_000


def test_normalize_messages_keeps_message_id_for_the_watcher():
    [row] = normalize_messages([{"text": "Реклама 11:00", "message_at": "2026-12-04T08:00:00+00:00", "message_id": 7}])
    assert row["message_id"] == 7


def _post(text, **extra):
    return {
        "text": text,
        "message_at": NOW - timedelta(hours=1),
        "url": "https://t.me/sportsru/1",
        "photos": ["https://cdn.t.me/p.jpg"],
        "views": 1000,
        **extra,
    }


def test_telegram_post_becomes_a_candidate_without_channel_tails():
    text = "Ямаль травмировал бедро и пропустит Эль Класико\nБарселона сообщила о сроках восстановления.\nПодписывайтесь @sportsru"
    item = post_to_item(_post(text.replace("Подписывайтесь @sportsru", "@sportsru")), SOURCE, NOW, 8, load_lexicon())
    assert item is not None
    assert item["source_kind"] == "telegram"
    assert item["title"].startswith("Ямаль травмировал")
    assert "@sportsru" not in item["post_text"]
    assert clean_post("Гол Мбаппе\nhttps://t.me/x") == "Гол Мбаппе"


def test_ads_forwards_and_text_without_photo_are_skipped():
    lexicon = load_lexicon()
    base = "Ямаль травмировал бедро и пропустит Эль Класико, Барселона сообщила о сроках."
    assert post_to_item(_post(base + " Промокод на ставку"), SOURCE, NOW, 8, lexicon) is None
    assert post_to_item(_post(base, forwarded=True), SOURCE, NOW, 8, lexicon) is None
    assert post_to_item(_post(base, photos=[]), SOURCE, NOW, 8, lexicon) is None
    resigned = post_to_item(_post("Тренер Ромы подал в отставку после поражения от Интера в Серии А."), SOURCE, NOW, 8, lexicon)
    assert resigned is None
    sack = post_to_item(_post("Тренер Ромы подал в отставку, клуб уже ищет замену на скамейке."), SOURCE, NOW, 8, lexicon)
    assert sack is not None


def test_finished_match_recap_never_becomes_a_candidate():
    lexicon = load_lexicon()
    recap = "«Барселона» снова обыграла «Сити». Для каталонцев это уже девятая победа подряд."
    assert post_to_item(_post(recap, message_at=NOW - timedelta(hours=10)), SOURCE, NOW, 24, lexicon) is None
    assert post_to_item(_post(recap, message_at=NOW - timedelta(minutes=20)), SOURCE, NOW, 24, lexicon) is not None
    assert post_to_item(_post(recap, message_at=NOW - timedelta(minutes=40)), SOURCE, NOW, 24, lexicon) is None
    live = "«Барселона» ведёт 1:0. Фермин забил на 12-й минуте домашнего матча."
    assert post_to_item(_post(live, message_at=NOW - timedelta(minutes=8)), SOURCE, NOW, 24, lexicon) is not None
    lineups = "СОСТАВЫ НА СУПЕРМАТЧ «БАРСЫ» И «СИТИ»\nВратари и защитники уже названы официально клубами."
    assert post_to_item(_post(lineups, message_at=NOW - timedelta(hours=13)), SOURCE, NOW, 24, lexicon) is None


def test_old_posts_are_outside_the_window():
    item = post_to_item(
        _post("Ямаль травмировал бедро и пропустит Эль Класико, Барселона сообщила о сроках.", message_at=NOW - timedelta(hours=10)),
        SOURCE,
        NOW,
        8,
        load_lexicon(),
    )
    assert item is None


def test_same_story_from_several_sources_rises_with_coverage():
    lexicon = load_lexicon()
    text = "Ямаль травмировал бедро и пропустит Эль Класико, Барселона сообщила о сроках."
    items = [
        post_to_item(_post(text, url=f"https://t.me/{name}/1"), {**SOURCE, "id": f"tg-{name}"}, NOW, 8, lexicon)
        for name in ("a", "b", "c")
    ]
    single = items[0]["score"]
    [lead] = dedupe_batch(items)
    assert lead["coverage"] == 3
    assert lead["score"] > single
    assert len(lead["also"]) == 2


def test_post_gaining_views_faster_than_channel_median_is_hot():
    lexicon = load_lexicon()
    texts = [
        "Ямаль травмировал бедро и пропустит Эль Класико, Барселона сообщила о сроках.",
        "Холанд хочет перейти в Барселону следующим летом, пишет El Nacional.",
        "Мбаппе может сменить Реал следующим летом, сообщает Marca.",
        "Салах продлил контракт с Ливерпулем до 2028 года, сообщил клуб.",
    ]
    views = [90000, 1000, 1100, 900]
    items = [
        post_to_item(_post(text, views=count, url=f"https://t.me/sportsru/{index}"), SOURCE, NOW, 8, lexicon)
        for index, (text, count) in enumerate(zip(texts, views))
    ]
    apply_views(items)
    assert items[0]["hot"] > 0
    assert items[0]["hot"] > items[1].get("hot", 0)


def test_rss_is_off_and_collect_keeps_only_telegram():
    root = Path(__file__).resolve().parents[1]
    sources = json.loads((root / "shared" / "sources.json").read_text(encoding="utf-8"))
    assert sources["rss_enabled"] is False
    assert fetch_news.active_feeds(sources) == []
    assert sources["telegram_channels"]
    rss = b"""<rss version="2.0"><channel><item>
      <title>Como beat Man Utd 4-0</title>
      <link>https://example.com/rss-only</link>
      <description>Result from the wire</description>
      <pubDate>Thu, 04 Dec 2026 11:00:00 GMT</pubDate>
    </item></channel></rss>"""
    items = fetch_news.collect(
        sources,
        {"championat": rss},
        {"tg-sportsru": [_post("Ямаль травмировал бедро и пропустит Эль Класико, Барселона сообщила о сроках.")]},
        NOW,
        8,
    )
    assert items
    assert {item["source_kind"] for item in items} == {"telegram"}


def test_older_posts_follow_the_fresh_ones():
    fresh = [{"url": "https://t.me/a/1", "age_hours": 1, "score": 10}]
    wider = [
        {"url": "https://t.me/a/1", "age_hours": 1, "score": 10},
        {"url": "https://t.me/a/2", "age_hours": 14, "score": 3},
        {"url": "https://t.me/a/3", "age_hours": 30, "score": 4},
    ]
    stacked = fetch_news.stack_candidates(fresh, wider, fresh_limit=30, older_limit=30)
    assert [item["url"] for item in stacked] == ["https://t.me/a/1", "https://t.me/a/2", "https://t.me/a/3"]


def _wrap(post_id: int, text: str) -> str:
    return f"""
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message" data-post="sportsru/{post_id}">
        <div class="tgme_widget_message_text js-message_text">{text}</div>
        <a class="tgme_widget_message_date"><time datetime="2026-12-04T11:00:00+00:00"></time></a>
      </div>
    </div>
    """


def test_second_preview_page_loads_older_posts(monkeypatch):
    from newsagent.channels import fetch_public_posts

    def fake_get(url, **kwargs):
        class Response:
            def raise_for_status(self):
                return None

            text = _wrap(100, "Свежий пост") if "before=" not in url else _wrap(80, "Чуть старше")

        return Response()

    monkeypatch.setattr("newsagent.channels.httpx.get", fake_get)
    posts = fetch_public_posts("sportsru", pages=2)
    assert [post["message_id"] for post in posts] == [100, 80]


def test_editor_skip_moves_to_the_older_story():
    spec = importlib.util.spec_from_file_location(
        "pick_story", Path(__file__).resolve().parents[1] / "scripts" / "pick_story.py"
    )
    pick = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pick)
    pool = [{"url": f"https://t.me/a/{index}", "score": 20 - index} for index in range(1, 11)]

    def rate(shortlist):
        ratings = {}
        for item in shortlist:
            ratings[item["url"]] = {"skip": item["url"] != "https://t.me/a/9", "importance": 8}
        return ratings, "test"

    selected, _rating, engine = pick.select_unskipped(pool, 8, rate, lambda item: True)
    assert selected["url"] == "https://t.me/a/9"
    assert engine == "test"


def test_short_table_heading_reaches_vision_but_generic_teaser_does_not():
    lexicon = load_lexicon()
    table = post_to_item(_post("Таблица АПЛ после 12-го тура"), SOURCE, NOW, 8, lexicon)
    assert table is not None and table["short_post"]
    assert post_to_item(_post("Смотрите, что в АПЛ!"), SOURCE, NOW, 8, lexicon) is None


def test_skip_bad_dates_and_view_counters_without_losing_a_channel():
    broken = HTML.replace("2026-12-04T11:00:00+00:00", "unknown")
    [row] = parse_public_html(broken + HTML.replace("24.4K", "1.2.3K"))
    assert row["views"] == 0 and row["message_id"] == 1234
    for stamp in (None, NOW + timedelta(minutes=1), NOW.replace(tzinfo=None)):
        assert post_to_item(dict(row, message_at=stamp), SOURCE, NOW, 12, load_lexicon()) is None


def test_next_page_timeout_preserves_the_fresh_page(monkeypatch):
    import httpx
    from newsagent.channels import fetch_public_posts

    def get(url, **kwargs):
        if "before=" in url:
            raise httpx.ReadTimeout("next page")
        return httpx.Response(200, request=httpx.Request("GET", url), text=HTML)

    monkeypatch.setattr(httpx, "get", get)
    assert [post["message_id"] for post in fetch_public_posts("sportsru", pages=2)] == [1234]
