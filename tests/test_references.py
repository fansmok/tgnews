"""Референс, задание и детали рамки должны относиться к одному стилю."""
import hashlib
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

from newsagent import art, channel, flux
from newsagent.card_layout import plan_layout
from newsagent.runtime import read_json, write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import compose_photo
import preview_references


def test_four_full_resolution_references_are_different_from_the_old_board():
    base = channel.reference_image()
    storyboard = (base.parent / "storyboard.jpg").read_bytes()
    files = set()
    for name in ("stadium", "pace", "feature", "tactics"):
        path = channel.check_reference(name)
        raw = path.read_bytes()
        assert raw != storyboard and raw not in files
        files.add(raw)
        with Image.open(path) as im:
            assert im.width == im.height and im.width >= 1080
    assert {sample[0] for sample in preview_references.SAMPLES} == {"stadium", *channel.visual()["references"]}


@pytest.mark.parametrize("template,badge,size,style", [
    ("result", "РЕЗУЛЬТАТ", (900, 1300), "pace"),
    ("fixture", "МАТЧ", (1500, 700), "stadium"),
    ("main", "ФАКТ", (1200, 800), "stadium"),
    ("main", "ДЕТАЛИ", (800, 1200), "feature"),
    ("stats", "РЕКОРД", (800, 1200), "pace"),
    ("quote", "ЦИТАТА", (1400, 800), "feature"),
    ("urgent", "ТРАВМА", (1000, 1000), "feature"),
    ("transfer", "АРЕНДА", (800, 1000), "feature"),
    ("transfer", "ТРАНСФЕР", (1300, 900), "pace"),
    ("infographic", "ТАБЛИЦА", (1000, 1400), "tactics"),
])
def test_routing_matches_prompts_in_both_families(template, badge, size, style):
    assert art.reference_style(template, badge, {}, size, "id") == style
    layout = plan_layout(template, badge, "Новая арена клуба", {})
    layout["reference_style"] = style
    for spec in flux.MODELS[1:]:
        if template == "infographic":
            prompt = art.infographic_prompt({"facts": ["Север | 1"]}, "Таблица", model=spec, layout=layout)
        else:
            prompt = art.build_prompt({}, {"title": "Новая арена клуба"}, template, {}, model=spec, layout=layout, source_size=size)
        assert channel.reference_look(style) in prompt
        assert "Image 1" in prompt and "Image 2" in prompt
        assert "миниатюр" not in prompt and "контент-борд" not in prompt
        assert len(prompt) < 2400


def test_neutral_style_is_stable_per_story_and_varies_across_stories():
    def choices():
        return [art.reference_style("main", "ТЕМА", {}, (900, 900), f"story-{i}") for i in range(20)]
    assert choices() == choices()
    assert set(choices()) == {"stadium", "feature"}


def test_missing_profile_and_broken_file_use_default_with_correct_light(tmp_path, monkeypatch):
    settings = channel.visual().copy()
    monkeypatch.setattr(channel, "visual", lambda: settings)
    original = channel.reference_image()
    settings.pop("references")
    assert channel.resolve_reference("feature") == ("stadium", original)
    damaged = tmp_path / "damaged.jpg"
    damaged.write_bytes(b"bad")
    settings["references"] = {"pace": {"file": str(damaged), "look": "wrong-style"}}
    src = tmp_path / "news.jpg"
    Image.new("RGB", (800, 600), "#111111").save(src)
    write_json(tmp_path / "story.json", {"title": "Итог матча", "action": "result"})
    write_json(tmp_path / "copy.json", {"title": "«Север» выиграл дерби"})
    write_json(tmp_path / "photo.json", {"file": "news.jpg", "status": "ok"})
    calls = []

    def render(photo, reference, prompt, dest, model):
        assert reference == original
        assert settings["look"] in prompt and "wrong-style" not in prompt
        calls.append(reference)
        with Image.open(original) as image:
            image.resize((600, 600)).save(dest)
        return {"model": model["id"], "task_id": "one"}

    monkeypatch.setattr(compose_photo, "render_card", render)
    assert compose_photo.compose(tmp_path) == 0
    meta = read_json(tmp_path / "design.json")
    assert meta["reference_hash"] == hashlib.sha256(original.read_bytes()).hexdigest()
    assert meta["unavailable_reference"] == "pace" and meta["reference_style"] == "stadium"
    assert len(calls) == 1


def test_reference_cache_multi_style_lock_invalidation_and_expiry(tmp_path, monkeypatch):
    paths = [tmp_path / "one.jpg", tmp_path / "two.jpg"]
    for path in paths:
        path.write_bytes(path.name.encode())
    calls = []
    now = [100.0]
    monkeypatch.setattr(flux.time, "time", lambda: now[0])
    monkeypatch.setattr(flux, "upload_image", lambda path: calls.append(path) or f"{path.name}-{len(calls)}")
    with ThreadPoolExecutor(max_workers=4) as pool:
        urls = list(pool.map(flux.upload_reference_cached, [paths[0]] * 4))
    assert len(set(urls)) == 1 and calls == [paths[0]]
    second = flux.upload_reference_cached(paths[1])
    assert flux.upload_reference_cached(paths[0]) == urls[0]
    paths[0].write_bytes(b"replacement")
    assert flux.upload_reference_cached(paths[0]) != urls[0]
    assert flux.upload_reference_cached(paths[1]) == second
    now[0] += flux.REFERENCE_TTL
    assert flux.upload_reference_cached(paths[1]) != second
    assert calls == [paths[0], paths[1], paths[0], paths[1]]


def test_review_sheet_stays_out_of_model_inputs_and_orphan_line_is_avoided(tmp_path):
    with pytest.raises(ValueError):
        preview_references.preview(channel.reference_image())
    title = "«Север» и «Юг» сыграют на новой арене"
    layout = plan_layout("fixture", "МАТЧ", title, {})
    assert len(layout["type"]["headline"]["lines"]) == 2
    dest = tmp_path / "preview.jpg"
    preview_references.preview(dest)
    with Image.open(dest) as image:
        image.verify()
