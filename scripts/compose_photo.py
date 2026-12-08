#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.branding import (  # noqa: E402
    brand_spec,
    compose_infographic,
    crop_watermark,
    pick_template,
    pillow_footer,
)
from newsagent.runtime import load_dotenv, read_json, write_json  # noqa: E402


def compose_infographic_card(run_dir: Path, story: dict, photo: dict, force: bool) -> int:
    kind = read_json(run_dir / "photo-kind.json") if (run_dir / "photo-kind.json").exists() else {}
    out = run_dir / "designed.jpg"
    design_path = run_dir / "design.json"
    fingerprint = hashlib.sha256((run_dir / photo["file"]).read_bytes())
    fingerprint.update(json.dumps(kind, sort_keys=True, ensure_ascii=False).encode())
    input_hash = fingerprint.hexdigest()
    if design_path.exists() and out.exists() and not force:
        previous = read_json(design_path)
        if previous.get("status") == "ok" and previous.get("input_hash") == input_hash:
            print(f"reused infographic {previous.get('width')}x{previous.get('height')}")
            return 0
    source_path = run_dir / photo["file"]
    translation = {"translation": "off"}
    with Image.open(source_path) as opened:
        source = opened.convert("RGB")
    source = crop_watermark(source, str(kind.get("watermark") or "none"), float(kind.get("watermark_share") or 0))
    label = kind.get("label") or brand_spec()["templates"]["infographic"]["label"]
    image, meta = compose_infographic(source, label=label, footer=pillow_footer(story))
    image.save(out, quality=94, subsampling=0)
    with Image.open(run_dir / photo["file"]) as original:
        source_width, source_height = original.size
    meta.update(
        {
            "status": "ok",
            "engine": "infographic-frame",
            "file": "designed.jpg",
            "source_file": source_path.name,
            "source_width": source_width,
            "source_height": source_height,
            "input_hash": input_hash,
            "vision_engine": kind.get("engine"),
            **translation,
        }
    )
    write_json(design_path, meta)
    print(f"designed infographic {meta['width']}x{meta['height']} translation={translation['translation']}")
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    story = read_json(run_dir / "story.json")
    photo = read_json(run_dir / "photo.json")
    copy_path = run_dir / "copy.json"
    if not copy_path.exists():
        print("ERROR copy.json is required before design")
        return 1
    copy = read_json(copy_path)
    if story.get("visual") == "infographic":
        return compose_infographic_card(run_dir, story, photo, args.force)
    source = Image.open(run_dir / photo["file"])
    source_width, source_height = source.size
    template = pick_template(story, copy)
    design_path = run_dir / "design.json"
    if design_path.exists():
        previous_design = read_json(design_path)
        forced = str(previous_design.get("template") or "")
        same_story = previous_design.get("story_url") == story.get("url")
        if forced in brand_spec()["templates"] and same_story:
            template = forced
    out = run_dir / "designed.jpg"
    fingerprint = hashlib.sha256()
    fingerprint.update(json.dumps(story, sort_keys=True, ensure_ascii=False).encode())
    fingerprint.update(json.dumps(copy, sort_keys=True, ensure_ascii=False).encode())
    fingerprint.update(template.encode())
    fingerprint.update((run_dir / photo["file"]).read_bytes())
    input_hash = fingerprint.hexdigest()
    if design_path.exists() and out.exists() and not args.force:
        previous = read_json(design_path)
        if previous.get("status") == "ok" and previous.get("input_hash") == input_hash:
            print(f"reused {previous.get('engine', 'design')} template={template} 600x600")
            return 0
    meta = {
        "template": template,
        "story_url": story.get("url"),
        "size_id": "telegram-600",
        "width": 600,
        "height": 600,
        "scale": 1,
        "input_hash": input_hash,
    }
    plain = ImageOps.fit(source.convert("RGB"), (600, 600), method=Image.Resampling.LANCZOS)
    plain.save(out, quality=92, subsampling=0)
    meta["engine"] = "photo"
    meta.update(
        {
            "status": "ok",
            "file": "designed.jpg",
            "source_file": photo["file"],
            "source_width": source_width,
            "source_height": source_height,
        }
    )
    write_json(run_dir / "design.json", meta)
    print(f"designed {meta['size_id']} template={template} {meta['width']}x{meta['height']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
