#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.photos import MAX_BYTES, acceptable, extension, extract_og_image  # noqa: E402
from newsagent.runtime import load_dotenv, read_json, repo_root, write_json  # noqa: E402


def download(client: httpx.Client, url: str) -> bytes | None:
    try:
        with client.stream("GET", url) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                if len(data) + len(chunk) > MAX_BYTES:
                    return None
                data.extend(chunk)
            return bytes(data)
    except (httpx.HTTPError, httpx.InvalidURL):
        return None


def save_photo(run_dir: Path, story: dict, url: str, payload: bytes) -> bool:
    ok, _, width, height = acceptable(url, payload)
    if not ok:
        return False
    filename = f"photo.{extension(payload)}"
    (run_dir / filename).write_bytes(payload)
    write_json(run_dir / "photo.json",
               {"status": "ok", "file": filename, "source_url": url, "width": width, "height": height,
                "story_url": story.get("url"), "sha256": hashlib.sha256(payload).hexdigest()})
    print(f"photo={filename} {width}x{height}")
    return True


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    if not run_dir.is_absolute():
        run_dir = repo_root() / run_dir
    photo_meta = run_dir / "photo.json"
    cached = read_json(photo_meta) if photo_meta.exists() else {}
    story = read_json(run_dir / "story.json")
    urls = list(story.get("image_urls") or [])
    cached_file = run_dir / (cached.get("file") or "")
    if (not str(story.get("url", "")).startswith("tgpost:") and cached.get("status") == "ok" and cached_file.is_file() and story.get("url")
            and cached.get("story_url") == story["url"]
            and (not urls or cached.get("source_url") in urls)
            and cached.get("sha256") == hashlib.sha256(cached_file.read_bytes()).hexdigest()):
        print("photo reused")
        return 0
    if str(story.get("url", "")).startswith("tgpost:"):
        from newsagent.channel import sources
        from newsagent.checks import run_matches_profile
        from newsagent.private_news import read_photo

        reason = "private_photo_unavailable"
        try:
            result = read_photo(story, sources()["telegram_channels"]) if run_matches_profile(run_dir) else None
        except Exception as exc:
            result = None
            reason = f"private_photo_{type(exc).__name__}"
        if result and save_photo(run_dir, story, *result):
            return 0
        write_json(photo_meta, {"status": "fail", "file": "", "detail": reason})
        print(f"NO_PHOTO {reason}")
        return 1
    headers = {"User-Agent": "Mozilla/5.0"}
    with httpx.Client(headers=headers, follow_redirects=True, timeout=25) as client:
        if story.get("url") and not (story.get("source_kind") == "telegram" and urls):
            page = download(client, story["url"])
            if page:
                (run_dir / "source-page.html").write_bytes(page)
                og = extract_og_image(story["url"], page.decode("utf-8", "replace"))
                if og and og not in urls:
                    urls.append(og)
        for url in urls:
            if url.startswith("tgphoto:"):
                continue
            payload = download(client, url)
            if payload and save_photo(run_dir, story, url, payload):
                return 0
    write_json(run_dir / "photo.json", {"status": "fail", "file": "", "detail": "no acceptable image"})
    print("NO_PHOTO")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
