from __future__ import annotations

import io
import re
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from PIL import Image, ImageStat

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
BAD_URL = re.compile(r"logo|sprite|favicon|avatar|placeholder|1x1|pixel|doubleclick|adservice|banner|stitcher", re.IGNORECASE)
LOGO_NEGATION = re.compile(r"(?:^|[^A-Za-z0-9])(?:no|without)[_-]?logo", re.IGNORECASE)
MIN_BYTES = 15_000
MIN_SIDE = 320
MAX_BYTES = 5_000_000


def extract_og_image(page_url: str, html: str) -> str | None:
    soup = BeautifulSoup(html, "lxml")
    for attrs in (
        {"property": "og:image"},
        {"name": "twitter:image"},
        {"property": "og:image:url"},
    ):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            return urljoin(page_url, tag["content"].strip())
    return None


def url_blocked(url: str) -> bool:
    cleaned = LOGO_NEGATION.sub(" ", url)
    return BAD_URL.search(cleaned) is not None


def acceptable(url: str, payload: bytes) -> tuple[bool, str, int, int]:
    if url_blocked(url):
        return False, "bad_url", 0, 0
    if not MIN_BYTES <= len(payload) <= MAX_BYTES:
        return False, "bad_size", 0, 0
    if not (payload.startswith(b"\xff\xd8") or payload.startswith(b"\x89PNG") or payload.startswith(b"RIFF")):
        return False, "bad_magic", 0, 0
    try:
        with Image.open(io.BytesIO(payload)) as image:
            width, height = image.size
            if width * height > 25_000_000 or image.format not in {"JPEG", "PNG", "WEBP"}:
                return False, "bad_image", width, height
            image.verify()
        # verify() у JPEG может не заметить обрыв после заголовка.
        with Image.open(io.BytesIO(payload)) as image:
            image.load()
            # Не тратим генерацию на одноцветную заглушку или пустой слой.
            if "A" in image.getbands() and not image.getchannel("A").getbbox():
                return False, "empty_image", width, height
            if max(ImageStat.Stat(image.convert("RGB").resize((96, 96))).stddev) < 3:
                return False, "empty_image", width, height
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        return False, "bad_image", 0, 0
    if min(width, height) < MIN_SIDE:
        return False, "too_small", width, height
    if width / height > 3 or height / width > 3:
        return False, "banner", width, height
    return True, "ok", width, height


def extension(payload: bytes) -> str:
    if payload.startswith(b"\xff\xd8"):
        return "jpg"
    if payload.startswith(b"\x89PNG"):
        return "png"
    return "webp"
