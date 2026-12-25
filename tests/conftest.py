import os

# В Automation у pytest может быть боевое окружение. Пустое значение не даёт
# load_dotenv() вернуть ключ из .env, в том числе в дочерних процессах.
os.environ["KIE_API_KEY"] = ""
os.environ["PUBLISH_ALLOW"] = "no"

import httpx
import pytest

from newsagent import difficulties, editor, gemini, kie_jobs, runtime


@pytest.fixture(autouse=True)
def block_kie_transport(monkeypatch):
    """Последний рубеж, даже если тест подменил авторизацию, но забыл подменить HTTP."""
    sync = httpx.HTTPTransport.handle_request
    asynchronous = httpx.AsyncHTTPTransport.handle_async_request

    def check(request):
        host = request.url.host.lower().rstrip(".")
        if host in {"kie.ai", "redpandaai.co"} or host.endswith((".kie.ai", ".redpandaai.co")):
            pytest.fail("Тест обратился к реальному транспорту Kie. Подмените HTTP.")

    def guarded(self, request):
        check(request)
        return sync(self, request)

    async def guarded_async(self, request):
        check(request)
        return await asynchronous(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guarded_async)


@pytest.fixture(autouse=True)
def isolated_caches(tmp_path, monkeypatch):
    def isolated_incident(**kwargs):
        kwargs["queue_path"] = kwargs.get("queue_path") or tmp_path / "pipeline-fix-queue.md"
        return runtime.append_incident(**kwargs)

    monkeypatch.setattr(difficulties, "append_incident", isolated_incident)
    monkeypatch.setattr(difficulties, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(gemini, "_down_path", lambda: tmp_path / "gemini-down.json")
    monkeypatch.setattr(editor, "cache_path", lambda: tmp_path / "editor-cache.json")
    monkeypatch.setattr(kie_jobs, "repo_root", lambda: tmp_path)
