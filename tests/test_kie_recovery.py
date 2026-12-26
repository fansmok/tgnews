"""Kie заменён локальным транспортом. Повторно запрашивать можно только статус уже созданной задачи."""
import io

import httpx
import pytest
from PIL import Image

from newsagent import flux
from newsagent.runtime import read_json


def _render(tmp_path, monkeypatch, responses):
    photo = tmp_path / "news.jpg"
    photo.write_bytes(b"source")
    ref = tmp_path / "ref.jpg"
    ref.write_bytes(b"reference")
    dest = tmp_path / "designed.jpg"
    calls = []
    responses = iter(responses)

    def post(url, **kwargs):
        calls.append("POST")
        return httpx.Response(200, request=httpx.Request("POST", url), json=next(responses))

    def get(url, **kwargs):
        calls.append("GET")
        item = next(responses)
        payload = {"content": item} if isinstance(item, bytes) else {"json": item}
        return httpx.Response(200, request=httpx.Request("GET", url), **payload)

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(flux, "_auth", lambda: {})
    monkeypatch.setattr(flux, "upload_image", lambda path: path.name)
    monkeypatch.setattr(flux.time, "sleep", lambda _: None)

    def render():
        return flux.render_infographic(photo, ref, "Таблица", dest, 1080, model=flux.MODELS[1])

    return render, calls, dest


CREATE = {"code": 200, "data": {"taskId": "one"}}
SUCCESS = {"code": 200, "data": {"state": "success", "resultJson": {"resultUrls": ["https://example.test/result"]}}}


def _image(side):
    buf = io.BytesIO()
    Image.new("RGB", (side, side), "white").save(buf, "JPEG")
    return buf.getvalue()


def test_temporary_bad_status_and_delayed_result_only_retry_get(tmp_path, monkeypatch):
    render, calls, dest = _render(tmp_path, monkeypatch, [
        CREATE, b"<html>", {"code": 200, "data": {"state": "success", "resultJson": "{"}}, SUCCESS, _image(1024)
    ])
    assert render()["task_id"] == render()["task_id"] == "one"
    with Image.open(dest) as image:
        assert image.size == (1080, 1080)
    dest.write_bytes(b"modified")
    with pytest.raises(ValueError, match="changed"):
        render()
    assert calls == ["POST", "GET", "GET", "GET", "GET"]


@pytest.mark.parametrize("response", [None, {"code": 200, "data": []}, {"code": 200, "data": {"taskId": 0}}])
def test_create_without_receipt_is_not_repeated(tmp_path, monkeypatch, response):
    render, calls, _ = _render(tmp_path, monkeypatch, [response])
    for _ in range(2):
        with pytest.raises(flux.FluxUnavailable):
            render()
    assert calls == ["POST"]


def test_bad_status_has_a_limit(tmp_path, monkeypatch):
    render, calls, _ = _render(tmp_path, monkeypatch, [CREATE, b"", b"{", b"null"])
    with pytest.raises(flux.FluxUnavailable):
        render()
    assert calls == ["POST", "GET", "GET", "GET"]


@pytest.mark.parametrize("bad", [_image(600), b"truncated file"], ids=["thumbnail", "corrupt"])
def test_bad_result_stays_rejected_after_interruption(tmp_path, monkeypatch, bad):
    render, calls, dest = _render(tmp_path, monkeypatch, [CREATE, SUCCESS, bad])
    with pytest.raises((ValueError, OSError)):
        render()
    assert not dest.exists() and read_json(tmp_path / "kie-job.json")["status"] == "invalid_card"
    with pytest.raises(ValueError, match="invalid card"):
        render()
    assert calls == ["POST", "GET", "GET"]


def test_expired_download_only_refreshes_existing_task(tmp_path, monkeypatch):
    render, calls, dest = _render(tmp_path, monkeypatch, [CREATE, SUCCESS, SUCCESS, _image(1024)])
    get = httpx.get
    ids = []
    expired = []

    def get_with_expired_url(url, **kwargs):
        if url.endswith("/recordInfo"):
            ids.append(kwargs["params"]["taskId"])
        elif not expired:
            expired.append(url)
            return httpx.Response(403, request=httpx.Request("GET", url))
        return get(url, **kwargs)

    monkeypatch.setattr(httpx, "get", get_with_expired_url)
    assert render()["task_id"] == "one" and dest.exists()
    assert ids == ["one", "one"] and calls.count("POST") == 1 and len(expired) == 1
