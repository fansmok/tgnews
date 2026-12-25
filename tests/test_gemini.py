import json

import httpx

from newsagent import gemini
from newsagent.gemini import GeminiUnavailable


def test_generate_json_reads_model_text(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test")

    class Response:
        status_code = 200

        def json(self):
            return {
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"title": "Гол"}, ensure_ascii=False)}]}}
                ]
            }

    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: Response())
    data, model = gemini.generate_json("привет", {"type": "OBJECT"}, temperature=0.2)
    assert data["title"] == "Гол"
    assert model == "gemini-test"


def test_geo_block_stops_at_once_and_is_remembered(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    calls = []

    class Response:
        status_code = 400
        text = '{"error": {"message": "User location is not supported for the API use.", "status": "FAILED_PRECONDITION"}}'

    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: calls.append(1) or Response())
    for _ in range(3):
        try:
            gemini.generate_json("привет", {"type": "OBJECT"}, temperature=0.2)
        except GeminiUnavailable:
            pass
    assert len(calls) == 1


def test_missing_key_is_unavailable(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    try:
        gemini.generate_json("привет", {"type": "OBJECT"}, temperature=0.2)
    except GeminiUnavailable as exc:
        assert "GEMINI_API_KEY" in str(exc)
    else:
        raise AssertionError("expected GeminiUnavailable")


def test_invalid_json_and_wrong_field_type_trigger_safe_retry(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    replies = iter(["{", '{"facts": "wrong"}', '{"facts": ["Кейн | 18"]}'])

    def post(*args, **kwargs):
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": next(replies)}]}}]})

    monkeypatch.setattr(httpx, "post", post)
    schema = {"type": "OBJECT", "properties": {"facts": {"type": "ARRAY", "items": {"type": "STRING"}}},
              "required": ["facts"]}
    data, _ = gemini.generate_json("тест", schema, temperature=0)
    assert data["facts"] == ["Кейн | 18"]


def test_payment_required_tries_next_flash_model(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.setattr(
        gemini,
        "model_order",
        lambda: ["gemini-3.8-flash", "gemini-2.5-flash"],
    )
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if "gemini-3.8-flash:" in url:
            return httpx.Response(402)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"facts": []}'}]}}]})

    monkeypatch.setattr(httpx, "post", post)
    schema = {
        "type": "OBJECT",
        "properties": {"facts": {"type": "ARRAY", "items": {"type": "STRING"}}},
        "required": ["facts"],
    }
    _, model = gemini.generate_json(
        "vision",
        schema,
        temperature=0,
        images=[gemini.image_part(b"jpeg")],
    )
    assert model == "gemini-2.5-flash"
    assert any("gemini-3.8-flash:" in url for url in calls)
    assert any("gemini-2.5-flash:" in url for url in calls)


def test_missing_models_do_not_block_available_model(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.setattr(gemini, "model_order", lambda: ["old", "missing", "available"])

    def post(url, **kwargs):
        if "available:" not in url:
            return httpx.Response(404)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]})

    monkeypatch.setattr(httpx, "post", post)
    _, model = gemini.generate_json("тест", {"type": "OBJECT"}, temperature=0)
    assert model == "available"
