from newsagent.flux import (
    FluxUnavailable,
    MODELS,
    build_prompt,
    infographic_prompt,
    non_retryable_error,
    render_card,
    task_payload,
    timeout_error,
)


def test_prompt_uses_light_reference_and_centers_the_news_photo():
    text = build_prompt(
        {"title": "English title"},
        {"title": "Винисиус думает об уходе"},
        "quote",
        {"quote": "Я хочу играть", "attribution": "Винисиус", "score": "", "amount": "", "stat_value": ""},
    )
    assert text.startswith("Image 1 — референс канала")
    assert "только палитру и свет" in text and "Не переноси объекты" in text
    assert "Image 2 — фото события" in text
    assert "апскейл" in text.lower()
    assert "фигуру с этого фото" in text
    assert "инфографика" in text
    assert "водяной знак" in text
    assert "шаблон «Цитата»" in text
    assert "по-русски" in text
    assert "Картинка строго без логотипов" in text
    assert "В верхней шапке не пиши GOL88.RU" in text
    assert "GOL88.RU" in text
    assert "#D4BA5B" in text
    assert "плашку-капсулу" in text
    assert "#0B5D28" in text
    assert "контровой свет" in text
    assert "Не пиши просмотры, дату и время" in text
    assert "«Я хочу играть»" in text
    assert "Бейдж строго один и только с текстом «ЦИТАТА»" in text
    assert "Это не трансферная карточка" in text


def test_prompt_picks_result_transfer_or_plain_photo():
    result = build_prompt({}, {"title": "Сити победил"}, "result", {"quote": "", "score": "2 : 1", "amount": ""})
    transfer = build_prompt({}, {"title": "Переход закрыт"}, "transfer", {"quote": "", "score": "", "amount": "45 млн евро"})
    plain = build_prompt(
        {"action": "contract", "title": "Тренер продлил контракт"},
        {"title": "Тренер продлил контракт"},
        "main",
        {"quote": "", "score": "", "amount": ""},
    )
    assert "результат матча" in result
    assert "2 : 1" in result
    assert "трансфер" in transfer.lower()
    assert "45 млн евро" in transfer
    assert "премиальный фото-постер" in plain
    assert "не придумывай" in plain
    assert "Бейдж строго один и только с текстом «КОНТРАКТ»" in plain
    assert "«НОВОСТЬ»" in plain  # в списке запрещённых
    assert "Это не трансферная карточка" in plain
    urgent = build_prompt(
        {"action": "sack", "title": "Тренер уволен"},
        {"title": "Тренер уволен"},
        "urgent",
        {"quote": "", "score": "", "amount": ""},
    )
    assert "Бейдж строго один и только с текстом «ОТСТАВКА»" in urgent
    assert "Это не трансферная карточка" in urgent


def test_card_models_request_1k_and_the_right_image_field():
    urls = ["https://cdn.example/board.jpg", "https://cdn.example/photo.jpg"]
    banana3, banana21, gpt = MODELS
    first = task_payload(banana3, urls, "постер", resolution="4K")
    second = task_payload(banana21, urls, "постер", resolution="2K")
    third = task_payload(gpt, urls, "постер", resolution="4K")
    assert first["model"] == "nano-banana-3"
    assert first["input"]["resolution"] == "1K"
    assert first["input"]["image_input"] == urls
    assert "input_urls" not in first["input"]
    assert second["model"] == "nano-banana-2-1"
    assert second["input"]["resolution"] == "2K"
    assert second["input"]["aspect_ratio"] == "1:1"
    assert third["model"] == "gpt-image-2-6/economy-image-to-image"
    assert "resolution" not in third["input"]
    assert third["input"]["input_urls"] == urls
    assert third["input"]["output_format"] == "png"
    assert third["input"]["aspect_ratio"] == "1:1"
    assert "image_input" not in third["input"]


def test_timeout_does_not_start_a_second_card(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake(photo, reference, prompt, dest, **_kwargs):
        calls["n"] += 1
        raise FluxUnavailable("generation timed out")

    monkeypatch.setattr("newsagent.flux._render_once", fake)
    try:
        render_card(tmp_path / "photo.jpg", None, "prompt", tmp_path / "designed.jpg")
    except FluxUnavailable as exc:
        assert timeout_error(str(exc))
    else:
        raise AssertionError("timeout must surface")
    assert calls["n"] == 1


def test_non_retryable_detects_billing_errors():
    assert non_retryable_error("Credits insufficient : Please top up to continue.") is True
    assert non_retryable_error("upload failed") is False


def test_billing_errors_do_not_retry(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake(photo, reference, prompt, dest, **_kwargs):
        calls["n"] += 1
        raise FluxUnavailable("Credits insufficient : top up")

    monkeypatch.setattr("newsagent.flux._render_once", fake)
    try:
        render_card(tmp_path / "photo.jpg", None, "prompt", tmp_path / "designed.jpg")
    except FluxUnavailable:
        pass
    assert calls["n"] == 1


def test_card_errors_are_not_retried(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake(photo, reference, prompt, dest, **_kwargs):
        calls["n"] += 1
        raise FluxUnavailable("upload failed")

    monkeypatch.setattr("newsagent.flux._render_once", fake)
    failed = False
    try:
        render_card(tmp_path / "photo.jpg", None, "prompt", tmp_path / "designed.jpg")
    except FluxUnavailable:
        failed = True
    assert failed is True
    assert calls["n"] == 1


def test_pending_task_is_resumed_without_a_second_create(tmp_path, monkeypatch):
    from newsagent import flux

    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"jpeg-bytes")
    dest = tmp_path / "designed.jpg"
    spec = {"id": "nano-banana-2-1", "label": "Nano Banana 2.1"}
    key = flux._input_key(photo, "prompt", spec, 600)
    (tmp_path / "kie-job.json").write_text(
        '{"task_id": "task-1", "input_key": "%s", "status": "pending"}' % key,
        encoding="utf-8",
    )
    created = {"n": 0}

    def no_create(*_args, **_kwargs):
        created["n"] += 1
        raise AssertionError("second Kie task")

    monkeypatch.setattr(flux, "_create_task", no_create)
    monkeypatch.setattr(flux, "_wait", lambda task_id, timeout=0: "https://example.test/card.jpg")
    monkeypatch.setattr(flux, "_save_card", lambda *_args, **_kwargs: dest.write_bytes(b"card"))
    meta = flux._render_once(photo, None, "prompt", dest, model=spec)
    assert created["n"] == 0
    assert meta["task_id"] == "task-1"
    assert dest.exists()
    dest.unlink()
    try:
        flux._render_once(photo, None, "другой промпт", dest, model=spec)
    except AssertionError:
        raise
    assert created["n"] == 0


def test_unrecorded_kie_task_does_not_create_another(tmp_path, monkeypatch):
    from newsagent import flux

    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"jpeg-bytes")
    dest = tmp_path / "designed.jpg"
    (tmp_path / "kie-job.json").write_text('{"status": "creating"}', encoding="utf-8")
    monkeypatch.setattr(flux, "_create_task", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("second Kie task")))
    try:
        flux._render_once(photo, None, "prompt", dest, model={"id": "nano-banana-2-1", "label": "Nano Banana 2.1"})
    except flux.FluxUnavailable as exc:
        assert "not recorded" in str(exc)
    else:
        raise AssertionError("creating job must not open a second task")


def test_fallback_publishes_the_source_photo_unchanged(tmp_path, monkeypatch):
    import sys
    from PIL import Image
    from newsagent.runtime import write_json, read_json

    source = Image.new("RGB", (1200, 800), (40, 80, 120))
    source.save(tmp_path / "photo.jpg")
    write_json(tmp_path / "story.json", {"title": "Новость", "action": "news"})
    write_json(tmp_path / "photo.json", {"status": "ok", "file": "photo.jpg", "width": 1200, "height": 800})
    write_json(tmp_path / "copy.json", {"title": "Заголовок", "paragraphs": ["Текст"], "bold_spans": ["Текст"]})

    def fake_render(*args, **kwargs):
        raise FluxUnavailable("Credits insufficient : balance isn’t enough")

    monkeypatch.setattr("newsagent.flux.render_card", fake_render)
    monkeypatch.setattr(sys, "argv", ["compose_photo.py", "--run-dir", str(tmp_path)])

    from newsagent.runtime import repo_root
    sys.path.insert(0, str(repo_root() / "scripts"))
    import compose_photo
    assert compose_photo.main() == 0

    design = read_json(tmp_path / "design.json")
    assert design["status"] == "ok"
    assert design["engine"] == "photo"
    assert design["fallback"] == "source"
    assert design["width"] == 1200 and design["height"] == 800
    original = (tmp_path / "photo.jpg").read_bytes()
    assert (tmp_path / "designed.jpg").read_bytes() == original


def test_infographic_prompt_keeps_every_fact():
    text = infographic_prompt(
        {"facts": ["Реал 4, Арсенал 2"], "numbers": ["4", "2"], "summary_ru": "таблица Лиги чемпионов"},
        "Таблица Лиги чемпионов",
    )
    assert "не вставляй исходник как есть" in text
    assert "Реал 4, Арсенал 2" in text
    assert "Числа, которые обязаны остаться все и без замен: 4, 2" in text
    assert "Таблица Лиги чемпионов" in text


def _infographic_run(tmp_path):
    from PIL import Image
    from newsagent.runtime import write_json

    Image.new("RGB", (900, 700), (20, 40, 20)).save(tmp_path / "photo.jpg")
    write_json(
        tmp_path / "story.json",
        {"title": "Таблица Лиги чемпионов", "visual": "infographic", "url": "https://t.me/src/1"},
    )
    write_json(tmp_path / "photo.json", {"status": "ok", "file": "photo.jpg", "width": 900, "height": 700})
    write_json(tmp_path / "copy.json", {"title": "Таблица Лиги чемпионов", "paragraphs": ["Реал выше Арсенала"]})
    write_json(
        tmp_path / "photo-kind.json",
        {"kind": "infographic", "subtype": "standings", "structural": True, "facts": ["Реал 4"], "numbers": ["4", "2"]},
    )


def _legacy_ocr(path, *, source=False, numbers=("4", "2")):
    assert path.name == ("photo.jpg" if source else "designed.jpg")
    return {"data_complete": True, "numbers": ["4", "2"] if source else list(numbers),
            "facts": ["Реал | 4", "Арсенал | 2"]}


def _generated_board(dest, side):
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (side, side), "darkgreen")
    ImageDraw.Draw(image).rectangle((100, 250, 950, 450), fill="white")
    image.save(dest)


def test_infographic_is_redrawn_only_when_numbers_match(tmp_path, monkeypatch):
    import sys
    from newsagent.runtime import read_json, repo_root

    _infographic_run(tmp_path)
    monkeypatch.setenv("KIE_API_KEY", "test")
    calls = {"n": 0}

    def fake_render(photo, reference, prompt, dest, side, model=None):
        calls["n"] += 1
        _generated_board(dest, side)
        return {"task_id": "card", "model": "nano-banana", "model_label": "Nano Banana 2.1", "width": side, "height": side}

    sys.path.insert(0, str(repo_root() / "scripts"))
    import compose_photo

    monkeypatch.setattr(compose_photo, "render_infographic", fake_render)
    monkeypatch.setattr(compose_photo, "read_board", lambda path, **kw: _legacy_ocr(path, numbers=["9"], **kw))
    monkeypatch.setattr(sys, "argv", ["compose_photo.py", "--run-dir", str(tmp_path)])
    assert compose_photo.main() == 1
    assert calls["n"] == 1
    design = read_json(tmp_path / "design.json")
    assert design["status"] == "fail"
    assert design["numbers_ok"] is False
    assert not (tmp_path / "designed.jpg").exists()

    calls["n"] = 0
    monkeypatch.setattr(compose_photo, "read_board", _legacy_ocr)
    assert compose_photo.main() == 1
    assert calls["n"] == 0
    design = read_json(tmp_path / "design.json")
    assert design["status"] == "fail"
    assert not (tmp_path / "designed.jpg").exists()


def test_infographic_redraw_succeeds_when_numbers_match(tmp_path, monkeypatch):
    import sys
    from newsagent.runtime import read_json, repo_root

    _infographic_run(tmp_path)
    monkeypatch.setenv("KIE_API_KEY", "test")
    calls = {"n": 0}

    def fake_render(photo, reference, prompt, dest, side, model=None):
        calls["n"] += 1
        _generated_board(dest, side)
        return {"task_id": "card", "model": "nano-banana", "model_label": "Nano Banana 2.1", "width": side, "height": side}

    sys.path.insert(0, str(repo_root() / "scripts"))
    import compose_photo

    monkeypatch.setattr(compose_photo, "render_infographic", fake_render)
    monkeypatch.setattr(compose_photo, "read_board", _legacy_ocr)
    monkeypatch.setattr(sys, "argv", ["compose_photo.py", "--run-dir", str(tmp_path)])
    assert compose_photo.main() == 0
    assert calls["n"] == 1
    design = read_json(tmp_path / "design.json")
    assert design["status"] == "ok"
    assert design["numbers_ok"] is True
    assert design["rows_ok"] and design["rows"] == 2
    assert read_json(tmp_path / "photo-kind.json")["facts"][-1] == "Арсенал | 2"
    assert compose_photo.main() == 0
    assert calls["n"] == 1
