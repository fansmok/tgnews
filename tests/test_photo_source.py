import io
import sys
from pathlib import Path

from PIL import Image

from newsagent.photos import acceptable
from newsagent.runtime import read_json, write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fetch_photo


def jpeg():
    data = io.BytesIO()
    Image.effect_noise((600, 600), 60).convert("RGB").save(data, format="JPEG", quality=90)
    return data.getvalue()


def test_incomplete_jpeg_is_not_passed_to_vision():
    data = jpeg()
    assert acceptable("story.jpg", data)[0]
    assert not acceptable("story.jpg", data[:len(data) // 2])[0]


def test_cached_photo_is_bound_to_the_source_and_content(tmp_path, monkeypatch):
    first, second = jpeg(), jpeg()
    calls = []

    def download(_client, url):
        calls.append(url)
        return first if url == "one.jpg" else second

    monkeypatch.setattr(fetch_photo, "download", download)
    monkeypatch.setattr(sys, "argv", ["fetch_photo", "--run-dir", str(tmp_path)])
    for name in ("one", "two"):
        write_json(tmp_path / "story.json", {"url": f"https://t.me/news/{name}", "image_urls": [f"{name}.jpg"],
                                             "source_kind": "telegram"})
        assert fetch_photo.main() == fetch_photo.main() == 0
        assert read_json(tmp_path / "photo.json")["source_url"] == f"{name}.jpg"
    assert calls == ["one.jpg", "two.jpg"]
    (tmp_path / "photo.jpg").write_bytes(first)
    assert fetch_photo.main() == 0 and (tmp_path / "photo.jpg").read_bytes() == second
    assert calls == ["one.jpg", "two.jpg", "two.jpg"]
