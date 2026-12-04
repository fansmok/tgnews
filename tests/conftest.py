import pytest

from newsagent import editor, gemini


@pytest.fixture(autouse=True)
def isolated_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(gemini, "_down_path", lambda: tmp_path / "gemini-down.json")
    monkeypatch.setattr(editor, "cache_path", lambda: tmp_path / "editor-cache.json")
