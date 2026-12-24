import pytest

from newsagent import editor, gemini, kie_jobs


@pytest.fixture(autouse=True)
def isolated_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(gemini, "_down_path", lambda: tmp_path / "gemini-down.json")
    monkeypatch.setattr(editor, "cache_path", lambda: tmp_path / "editor-cache.json")
    monkeypatch.setattr(kie_jobs, "repo_root", lambda: tmp_path)
    for key in ("KIE_REDIS_REST_URL", "KIE_REDIS_REST_TOKEN"):
        monkeypatch.setenv(key, "")
