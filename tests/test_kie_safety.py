"""Денежные операции запрещены даже при неверной подмене генератора."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from PIL import Image

from newsagent import flux, runtime
from newsagent.checks import placeholder_title
from newsagent.runtime import write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import compose_photo


def test_pytest_never_restores_key_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "repo_root", lambda: tmp_path)
    name = "KIE_API_KEY"
    (tmp_path / ".env").write_text(f"{name}=dummy\nPUBLISH_ALLOW=yes\n")
    runtime.load_dotenv()
    assert os.environ[name] == ""
    assert not runtime.publication_allowed()


def test_pytest_and_children_cannot_authorize_even_with_key(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLISH_ALLOW", "yes")
    monkeypatch.setenv("KIE_API_KEY", "dummy")
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("unexpected POST"))
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"data")
    with pytest.raises(flux.FluxUnavailable, match="в тестах"):
        flux.upload_image(photo)
    with pytest.raises(flux.FluxUnavailable, match="в тестах"):
        flux._create_task(["photo"], "prompt")
    child = """
import sys
sys.path.insert(0, sys.argv[1])
from newsagent import flux
assert 'pytest' not in sys.modules
try:
    flux._auth()
except flux.FluxUnavailable as exc:
    assert 'в тестах' in str(exc)
else:
    raise AssertionError('child inherited live access')
"""
    subprocess.run([sys.executable, "-c", child, str(runtime.repo_root() / "src")], check=True)
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    with pytest.raises(flux.FluxUnavailable, match="в тестах"):
        flux._auth()


@pytest.mark.parametrize("host", ["api.kie.ai", "kieai.redpandaai.co", "tempfile.redpandaai.co"])
def test_transport_stops_unmocked_requests(host, monkeypatch):
    # Транспорт вызываем без HTTP-клиента. Даже при регрессии пул не выйдет в сеть.
    import httpcore

    def unexpected(*args):
        raise AssertionError("request reached connection pool")

    monkeypatch.setattr(httpcore.ConnectionPool, "handle_request", unexpected)
    monkeypatch.setattr(httpcore.AsyncConnectionPool, "handle_async_request", unexpected)
    request = httpx.Request("POST", "https://" + host + "/")
    with pytest.raises(pytest.fail.Exception, match="транспорту Kie"):
        httpx.HTTPTransport().handle_request(request)
    with pytest.raises(pytest.fail.Exception, match="транспорту Kie"):
        asyncio.run(httpx.AsyncHTTPTransport().handle_async_request(request))


@pytest.mark.parametrize("title", ["Заголовок", " «ЗАГОЛОВОК!» ", "Тестовый заголовок", "Test title"])
def test_sample_post_stops_before_any_upload(tmp_path, monkeypatch, title):
    monkeypatch.setenv("PUBLISH_ALLOW", "yes")
    monkeypatch.setenv("KIE_API_KEY", "dummy")
    monkeypatch.setattr(compose_photo, "render_card", lambda *a, **kw: pytest.fail("unexpected render"))
    Image.new("RGB", (1200, 800), (40, 80, 120)).save(tmp_path / "photo.jpg")
    write_json(tmp_path / "story.json", {"title": "Новость", "action": "news"})
    write_json(tmp_path / "photo.json", {"file": "photo.jpg", "status": "ok"})
    write_json(tmp_path / "copy.json", {"title": title})
    assert compose_photo.compose(tmp_path) == 1
    assert not (tmp_path / "kie-job.json").exists()
    assert not (tmp_path / "design.json").exists()
    assert not placeholder_title("Защитник прошёл тест перед матчем")
