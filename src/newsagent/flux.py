from __future__ import annotations

import hashlib
import io
import json
import os
import time
from pathlib import Path

import httpx
from PIL import Image, ImageOps

from newsagent.branding import badge_label, brand_spec, forbidden_badges
from newsagent.channel import footer as channel_footer
from newsagent.channel import palette_phrase, visual

API = "https://api.kie.ai"
UPLOAD = "https://kieai.redpandaai.co"
# Тест трёх карточек. Лишние выключаются списком KIE_MODELS или одним KIE_MODEL.
MODELS = (
    {"id": "nano-banana-3", "label": "Nano Banana 3", "images": "image_input", "format": "jpg"},
    {"id": "nano-banana-2-1", "label": "Nano Banana 2.1", "images": "image_input", "format": "jpg"},
    {
        "id": "gpt-image-2-6/economy-image-to-image",
        "label": "GPT Image 2.6",
        "images": "input_urls",
        "format": "png",
        "resolution": False,
    },
)
MODEL = MODELS[1]["id"]
CARD_RESOLUTION = "1K"
OUT = 600
CARD_KIND = {
    "main": "премиальный фото-постер с коротким заголовком, шаблон «Главная карточка»",
    "urgent": "экстренная подача, шаблон «Срочно»",
    "transfer": "трансферный постер только для реальной сделки или перехода, шаблон «Трансфер»",
    "insider": "инсайд, шаблон «Инсайд»",
    "quote": "карточка цитаты, шаблон «Цитата»",
    "result": "результат матча, шаблон «Результат матча»",
    "fixture": "анонс матча, шаблон «Предстоящий матч»",
    "stats": "статистика, шаблон «Статистика»",
    "scandal": "скандал, шаблон «Скандал»",
    "meme": "мем, шаблон «Мем»",
}


class FluxUnavailable(RuntimeError):
    pass


def _key() -> str:
    key = os.environ.get("KIE_API_KEY", "").strip()
    if not key:
        raise FluxUnavailable("KIE_API_KEY is empty")
    return key


def model_by_id(model_id: str) -> dict:
    for spec in MODELS:
        if spec["id"] == model_id or spec["label"].lower() == model_id.lower():
            return spec
    return {"id": model_id, "label": model_id, "images": "image_input", "format": "jpg"}


def active_models() -> list[dict]:
    """KIE_MODELS — несколько моделей на тест. Пусто: одна KIE_MODEL, иначе Nano Banana 2.1."""
    raw = os.environ.get("KIE_MODELS", "").strip()
    if raw:
        found: list[dict] = []
        for name in raw.split(","):
            name = name.strip()
            if not name:
                continue
            spec = model_by_id(name)
            if spec not in found:
                found.append(spec)
        if found:
            return found
    pinned = os.environ.get("KIE_MODEL", "").strip()
    if pinned:
        return [model_by_id(pinned)]
    return [MODELS[1]]


def pick_model(key: str) -> dict:
    catalog = active_models()
    if len(catalog) == 1:
        return catalog[0]
    slot = int(hashlib.md5(key.encode()).hexdigest(), 16) % len(catalog)
    return catalog[slot]


def load_model(run_dir: Path, key: str = "") -> dict:
    """Модель слота. Файл пишется один раз, чтобы подпись и карточка совпали."""
    path = Path(run_dir) / "kie-model.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("id"):
                spec = model_by_id(str(data["id"]))
                if data.get("label"):
                    return {**spec, "label": str(data["label"])}
                return spec
        except (OSError, ValueError):
            pass
    spec = pick_model(key or path.parent.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"id": spec["id"], "label": spec["label"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    return spec


def _model() -> str:
    return pick_model("").get("id") or MODEL


def _template_art(template: str, badge: str) -> str:
    colors = brand_spec()["colors"]
    panel = colors["panel"]
    accent = colors["yellow"]
    arts = {
        "main": (
            f"Крупный поясной портрет героя в верхних двух третях кадра, внизу плотная тёмно-зелёная плашка {panel} с мягким градиентом. "
            f"Слева над заголовком ровно один жёлтый бейдж «{badge}» чёрными буквами. "
            f"Имя героя и название клуба в заголовке выдели жёлтым {accent}, остальной текст ярко-белым. Без стрелок обмена и без трансферной HUD-рамки."
        ),
        "urgent": (
            f"Экстренная подача: слева тонкий вертикальный красный акцент, ровно один красный бейдж «{badge}» белыми буквами, "
            "высокий драматический контраст на лице героя и крупный белый заголовок. Без жёлтого бейджа и без трансферных стрелок."
        ),
        "transfer": (
            f"Трансферный постер только потому что это реальная сделка или переход: вокруг фигуры тонкая технологичная HUD-рамка "
            f"с золотым и изумрудным свечением, ровно один тёмный бейдж «{badge}» белыми буквами. "
            f"Клуб и фамилию игрока выдели жёлтым {accent}. Если суммы в задании нет — сумму не рисуй."
        ),
        "insider": (
            f"Инсайдерская подача: изумрудный контровой свет вокруг силуэта, ровно один зелёный бейдж «{badge}», "
            "глубокий тёмный фон с мягкой стадионной дымкой и крупный заголовок."
        ),
        "quote": (
            f"Карточка цитаты: выразительный портрет спикера в верхних двух третях, ровно один жёлтый бейдж «{badge}», "
            "крупные золотые кавычки « », текст цитаты чистым белым и подпись автора жёлтым снизу."
        ),
        "result": (
            f"Табло результата: динамичный кадр матча, по центру очень крупный жёлтый счёт {accent}, "
            f"названия команд белым, сверху ровно один бейдж «{badge}»."
        ),
        "fixture": (
            f"Афиша матча: вечерний свет стадиона, ровно один бейдж «{badge}», крупная вывеска команд, чистое спортивное оформление."
        ),
        "stats": (
            f"Карточка статистики: портрет игрока и один главный показатель огромным жёлтым {accent}, "
            f"ровно один бейдж «{badge}», короткое пояснение рядом."
        ),
        "scandal": (
            f"Конфликт и напряжение: жёсткий контрастный свет, ровно один красный бейдж «{badge}», красная черта под заголовком."
        ),
        "meme": (
            f"Живой ироничный кадр с ровно одним жёлтым бейджем «{badge}» и крупной панчлайн-подписью."
        ),
    }
    return arts.get(template, arts["main"])


def build_prompt(story: dict, copy: dict, template: str, facts: dict) -> str:
    headline = (copy.get("title") or story.get("title") or "").strip()
    quote = (facts.get("quote") or "").strip()
    author = (facts.get("attribution") or "").strip()
    score = (facts.get("score") or "").strip()
    amount = (facts.get("amount") or "").strip()
    badge = badge_label(story, copy, template)
    kind = CARD_KIND.get(template, CARD_KIND["main"])
    art = _template_art(template, badge)
    banned = ", ".join(f"«{item}»" for item in forbidden_badges(badge)[:12])
    lines = [
        "Image 1 — контент-борд канала: бери только палитру, рамку и общий стиль. Это справочник, а не макет для копирования.",
        "Не копируй чужие примеры с борда: чужие заголовки, кота, чужие бейджи, лишние иконки, дату и просмотры.",
        f"Нужная картинка: {kind}.",
        f"Смысл карточки должен совпадать с заголовком ниже. Не добавляй визуальные намёки на другой тип события (трансферные стрелки, табло счёта, кавычки), если этого нет в заданном шаблоне.",
        "Никаких логотипов: ни эмблем FC, ни эмблем клубов, ни значков СМИ. Картинка строго без логотипов.",
        "Image 2 — фото события. Сохрани этот кадр: лицо, форму, трофей и реальный момент. Сделай апскейл и поправь свет, фигуру с этого фото не подменяй и второго героя не рисуй.",
        f"Визуальная подача: {visual()['look']}. Палитра {palette_phrase()}.",
        f"Композиция шаблона: {art}",
        f"Бейдж строго один и только с текстом «{badge}». Другие бейджи с контент-борда запрещены, в том числе {banned}.",
        "Собери одну квадратную карточку 1:1.",
        "Весь текст карточки только по-русски и дословно. Ничего не переводи и не перефразируй. Шрифт плотный геометрический гротеск как Montserrat ExtraBold, идеальная резкость букв без искажений.",
        f"В верхней шапке не пиши {channel_footer()} и не добавляй новую плашку. Плашки, цифры и схему, которые уже есть на исходном фото, оставь.",
        f"Ссылка на бренд: в нижней части карточки по центру размести аккуратную компактную тёмную плашку-капсулу с надписью «{channel_footer()}»: Montserrat Bold, цвет {visual()['footer_color']}. Нигде больше {channel_footer()} не дублируй.",
        "Не пиши просмотры, дату и время.",
        f"Заголовок дословно: {headline}",
    ]
    if quote:
        who = f" Автор: {author}." if author else ""
        lines.append(f"Вставь цитату дословно: «{quote}».{who}")
    if template == "result" and score:
        lines.append(f"Вставь только этот счёт: {score}")
    elif template == "transfer" and amount:
        lines.append(f"Вставь только эту цифру суммы: {amount}")
    elif template == "transfer" and not amount:
        lines.append("Сумму трансфера не указывай и не выдумывай.")
    elif template == "stats" and (facts.get("stat_value") or "").strip():
        lines.append(f"Вставь только этот показатель: {facts['stat_value'].strip()}")
    elif not quote:
        lines.append("Цитату, счёт и сумму не придумывай.")
    if template != "transfer":
        lines.append("Это не трансферная карточка: не ставь бейдж «ТРАНСФЕР», стрелки обмена и HUD-рамку перехода.")
    lines.append(
        "Если на исходном фото уже есть инфографика, список, плашка, цифры или схема, композиция портрета отменяется. "
        "Оставь фото и эту графику, переложи их в стиль канала, факты, числа и имена сохрани дословно. "
        "Голым портретом такую графику не заменяй. Убери водяной знак, логотип, юзернейм и плашку чужого канала."
    )
    return "\n".join(lines)


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {_key()}"}


def upload_image(path: Path) -> str:
    with path.open("rb") as handle:
        response = httpx.post(
            f"{UPLOAD}/api/file-stream-upload",
            headers=_auth(),
            files={"file": (path.name, handle, "image/jpeg")},
            data={"uploadPath": "newsagent", "fileName": f"{int(time.time())}-{path.name}"},
            timeout=60,
        )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("success") or payload.get("code") != 200:
        raise FluxUnavailable(payload.get("msg") or "upload failed")
    data = payload.get("data") or {}
    url = data.get("downloadUrl") or data.get("fileUrl") or data.get("url")
    if not url:
        raise FluxUnavailable("upload returned no url")
    return str(url)


def task_payload(
    spec: dict,
    image_urls: list[str],
    prompt: str,
    aspect_ratio: str = "1:1",
    resolution: str = CARD_RESOLUTION,
) -> dict:
    """Карточки Nano Banana запрашиваются в 1K. Economy у GPT Image 2.6 и так только 1K, поле resolution ей не передаём."""
    payload = {
        "prompt": prompt[:20000],
        spec["images"]: image_urls,
        "aspect_ratio": aspect_ratio,
        "output_format": spec.get("format") or "jpg",
    }
    if spec.get("resolution", True):
        if spec["id"] != MODEL or resolution not in {"1K", "2K", "4K"}:
            resolution = CARD_RESOLUTION
        payload["resolution"] = resolution
    return {"model": spec["id"], "input": payload}


def _create_task(
    image_urls: list[str],
    prompt: str,
    aspect_ratio: str = "1:1",
    resolution: str = CARD_RESOLUTION,
    model: dict | None = None,
) -> str:
    spec = model or pick_model(prompt[:80])
    response = httpx.post(
        f"{API}/api/v1/jobs/createTask",
        headers={**_auth(), "Content-Type": "application/json"},
        json=task_payload(spec, image_urls, prompt, aspect_ratio, resolution),
        timeout=60,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != 200:
        raise FluxUnavailable(payload.get("msg") or "createTask failed")
    task_id = ((payload.get("data") or {}).get("taskId") or "").strip()
    if not task_id:
        raise FluxUnavailable("createTask returned no taskId")
    return task_id


# Kie удаляет загруженные файлы через 24 часа.
REFERENCE_TTL = 20 * 3600


def upload_reference_cached(reference: Path) -> str:
    import hashlib

    cache_path = reference.parent / ".reference_url_cache.json"
    content = reference.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            fresh = time.time() - float(cached.get("uploaded_at") or 0) < REFERENCE_TTL
            if cached.get("hash") == digest and cached.get("url") and fresh:
                return str(cached["url"])
        except Exception:
            pass
    url = upload_image(reference)
    try:
        cache_path.write_text(json.dumps({"hash": digest, "url": url, "uploaded_at": time.time()}), encoding="utf-8")
    except Exception:
        pass
    return url


def _wait(task_id: str, timeout: float = 240) -> str:
    deadline = time.time() + timeout
    delay = 2.5
    while time.time() < deadline:
        response = httpx.get(
            f"{API}/api/v1/jobs/recordInfo",
            headers=_auth(),
            params={"taskId": task_id},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != 200:
            raise FluxUnavailable(payload.get("msg") or "recordInfo failed")
        data = payload.get("data") or {}
        state = data.get("state") or ""
        if state == "success":
            raw = data.get("resultJson") or "{}"
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            urls = parsed.get("resultUrls") or []
            if not urls:
                raise FluxUnavailable("result has no image")
            return str(urls[0])
        if state == "fail":
            raise FluxUnavailable(data.get("failMsg") or "generation failed")
        time.sleep(delay)
        delay = min(4.0, delay * 1.25)
    raise FluxUnavailable("generation timed out")


def timeout_error(message: str) -> bool:
    lowered = message.lower()
    return "timeout" in lowered or "timed out" in lowered


def non_retryable_error(message: str) -> bool:
    """Сбои биллинга и доступа не лечатся повтором в том же прогоне."""
    lowered = message.lower()
    tokens = (
        "credit",
        "balance",
        "insufficient",
        "top up",
        "billing",
        "payment",
        "access denied",
        "forbidden",
        "invalid api",
        "api key",
        "kie_api_key is empty",
    )
    return any(token in lowered for token in tokens)


RENDER_BUDGET = 420
ATTEMPT_WAIT = 150


def _job_path(dest: Path) -> Path:
    return dest.parent / "kie-job.json"


def _read_job(dest: Path) -> dict:
    path = _job_path(dest)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_job(dest: Path, payload: dict) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    _job_path(dest).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _input_key(photo: Path, prompt: str, spec: dict, size: int) -> str:
    digest = hashlib.sha256()
    digest.update(photo.read_bytes())
    digest.update(prompt.encode())
    digest.update(str(spec.get("id") or "").encode())
    digest.update(str(size).encode())
    return digest.hexdigest()


def _save_card(result_url: str, dest: Path, size: int) -> None:
    response = httpx.get(result_url, timeout=60, follow_redirects=True)
    response.raise_for_status()
    raw = dest.with_suffix(".flux.jpg")
    raw.write_bytes(response.content)
    image = Image.open(raw).convert("RGB")
    fitted = ImageOps.fit(image, (size, size), method=Image.Resampling.LANCZOS)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fitted.save(dest, quality=92, subsampling=0)
    raw.unlink(missing_ok=True)


def _render_once(
    photo: Path,
    reference: Path | None,
    prompt: str,
    dest: Path,
    wait_timeout: float = ATTEMPT_WAIT,
    size: int = OUT,
    model: dict | None = None,
) -> dict:
    """Одна платная задача Kie на этот файл. Повтор только дожидается уже созданный task_id."""
    spec = model or pick_model(str(photo))
    key = _input_key(photo, prompt, spec, size)
    job = _read_job(dest)
    meta = {
        "width": size,
        "height": size,
        "model": spec["id"],
        "model_label": spec["label"],
        "resolution": CARD_RESOLUTION,
    }
    # Один run_dir — одна платная задача, даже если промпт чуть изменился.
    if job.get("task_id") and job.get("status") == "success" and dest.exists():
        return {**meta, "task_id": str(job["task_id"])}
    if job.get("task_id") and job.get("status") == "fail":
        raise FluxUnavailable(str(job.get("error") or "generation failed"))
    if job.get("status") == "creating" and not job.get("task_id"):
        raise FluxUnavailable("previous Kie task was not recorded")
    task_id = str(job.get("task_id") or "")
    if not task_id:
        _write_job(
            dest,
            {
                "status": "creating",
                "input_key": key,
                "model": spec["id"],
                "model_label": spec["label"],
            },
        )
        urls = []
        if reference is not None:
            urls.append(upload_reference_cached(reference))
        urls.append(upload_image(photo))
        task_id = _create_task(urls, prompt, model=spec)
        _write_job(
            dest,
            {
                "task_id": task_id,
                "input_key": key,
                "status": "pending",
                "model": spec["id"],
                "model_label": spec["label"],
            },
        )
    try:
        result_url = _wait(task_id, timeout=wait_timeout)
        _save_card(result_url, dest, size)
    except Exception as exc:
        if timeout_error(str(exc)):
            raise
        _write_job(
            dest,
            {
                "task_id": task_id,
                "input_key": key,
                "status": "fail",
                "error": str(exc)[:300],
                "model": spec["id"],
                "model_label": spec["label"],
            },
        )
        raise
    _write_job(
        dest,
        {
            "task_id": task_id,
            "input_key": key,
            "status": "success",
            "model": spec["id"],
            "model_label": spec["label"],
        },
    )
    return {**meta, "task_id": task_id}


def infographic_prompt(kind: dict, headline: str) -> str:
    """Перерисовка чужой инфографики в стиле канала. Цифры и порядок строк заданы дословно."""
    facts = [str(item).strip() for item in (kind.get("facts") or []) if str(item).strip()]
    numbers = [str(item).strip() for item in (kind.get("numbers") or []) if str(item).strip()]
    summary = str(kind.get("summary_ru") or "").strip()
    lines = [
        "Image 1 — контент-борд канала: возьми только палитру, жёлтую рамку и общий стиль. Чужие примеры с борда не копируй.",
        "Image 2 — инфографика новости. Перерисуй её заново как карточку этого канала, не вставляй исходник как есть.",
        "Сохрани дословно каждую цифру, место, имя, клуб и порядок строк. Не добавляй строки, не выкидывай строки и не выдумывай факты.",
        "Надписи не на русском переведи на русский. Цифры, даты и счёт не меняй и не округляй.",
        "Убери чужой логотип СМИ, водяной знак и адрес чужого канала.",
        f"Верх карточки чистый. Внизу по центру одна плашка «{channel_footer()}».",
        f"Квадрат, текст крупный и читаемый, палитра {palette_phrase()}.",
        f"Заголовок карточки дословно: {headline}",
    ]
    if summary:
        lines.append(f"Смысл картинки: {summary}")
    if facts:
        lines.append("Факты дословно:\n" + "\n".join(f"- {item}" for item in facts[:12]))
    if numbers:
        lines.append("Числа, которые обязаны остаться все и без замен: " + ", ".join(numbers[:40]))
    return "\n".join(lines)


def render_infographic(
    photo: Path,
    reference: Path,
    prompt: str,
    dest: Path,
    side: int,
    model: dict | None = None,
) -> dict:
    """Одна перерисовка инфографики. Второй платный вызов на ту же картинку не открывается."""
    return _render_once(photo, reference, prompt, dest, size=side, model=model)


ASPECTS = {
    "1:1": 1.0,
    "2:3": 2 / 3,
    "3:2": 3 / 2,
    "3:4": 3 / 4,
    "4:3": 4 / 3,
    "4:5": 4 / 5,
    "5:4": 5 / 4,
    "9:16": 9 / 16,
    "16:9": 16 / 9,
}
TRANSLATE_RESOLUTION = "2K"


def nearest_aspect(width: int, height: int) -> str:
    ratio = width / max(1, height)
    return min(ASPECTS, key=lambda key: abs(ASPECTS[key] - ratio))


def translation_prompt(pairs: list[dict]) -> str:
    rows = "\n".join(f"- «{item['src']}» → «{item['ru']}»" for item in pairs[:60])
    return "\n".join(
        [
            "Это футбольная инфографика. Нужен точный перевод надписей на русский, а не новая картинка.",
            "Замени на месте только надписи из списка ниже. Тот же шрифт по стилю, тот же цвет, тот же размер и выравнивание.",
            "Всё остальное оставь без изменений: каждую цифру, проценты, даты, счёт, порядок строк, гербы клубов, флаги, фото игроков, фон, сетку таблицы, иконки.",
            "Не добавляй и не удаляй элементы, не перерисовывай людей, не меняй композицию и не кадрируй.",
            "Если надпись не помещается, уменьши кегль, но не сокращай слова и не трогай цифры.",
            "Список замен:",
            rows,
        ]
    )


def translate_image(photo: Path, pairs: list[dict], dest: Path, budget: float = 300) -> dict:
    """Перевод надписей инфографики. Результат не кадрируется: пропорции исходника сохраняются."""
    with Image.open(photo) as image:
        width, height = image.size
    aspect = nearest_aspect(width, height)
    prompt = translation_prompt(pairs)
    remaining = budget
    if remaining < 30:
        raise FluxUnavailable("translation budget exhausted")
    spec = model_by_id(MODEL)
    key = _input_key(photo, prompt, spec, 0)
    job = _read_job(dest)
    task_id = str(job.get("task_id") or "")
    if job.get("status") == "fail" and task_id:
        raise FluxUnavailable(str(job.get("error") or "translation failed"))
    if job.get("status") == "creating" and not task_id:
        raise FluxUnavailable("previous Kie task was not recorded")
    if not task_id:
        _write_job(dest, {"status": "creating", "input_key": key, "model": spec["id"]})
        task_id = _create_task(
            [upload_image(photo)],
            prompt,
            aspect_ratio=aspect,
            resolution=TRANSLATE_RESOLUTION,
            model=spec,
        )
        _write_job(dest, {"task_id": task_id, "input_key": key, "status": "pending", "model": spec["id"]})
    try:
        result_url = _wait(task_id, timeout=min(ATTEMPT_WAIT * 1.5, remaining))
        response = httpx.get(result_url, timeout=60, follow_redirects=True)
        response.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.open(io.BytesIO(response.content)).convert("RGB").save(dest, quality=94, subsampling=0)
    except Exception as exc:
        if not timeout_error(str(exc)):
            _write_job(dest, {"task_id": task_id, "input_key": key, "status": "fail", "error": str(exc)[:300], "model": spec["id"]})
        raise
    _write_job(dest, {"task_id": task_id, "input_key": key, "status": "success", "model": spec["id"]})
    return {"task_id": task_id, "model": MODEL, "aspect_ratio": aspect, "resolution": TRANSLATE_RESOLUTION}


def render_card(
    photo: Path,
    reference: Path | None,
    prompt: str,
    dest: Path,
    budget: float = RENDER_BUDGET,
    model: dict | None = None,
) -> dict:
    """Одна задача на карточку. Таймаут не открывает вторую: первая на Kie может ещё дорисоваться."""
    remaining = budget
    if remaining < 20:
        raise FluxUnavailable("generation budget exhausted")
    return _render_once(photo, reference, prompt, dest, wait_timeout=remaining, model=model)
