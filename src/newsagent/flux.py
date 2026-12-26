from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import os
import sys
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path

import httpx
from PIL import Image, ImageOps

from newsagent.art import build_prompt as build_prompt, infographic_prompt as infographic_prompt
from newsagent.kie_claims import reserve_job
from newsagent.kie_jobs import FluxUnavailable, JobLog, job_log
from newsagent.runtime import file_lock, publication_allowed, write_json

API = "https://api.kie.ai"
UPLOAD = "https://kieai.redpandaai.co"
# Разные контракты Kie. На сюжет выбирается одна модель.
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
_approved = ContextVar("kie_approved", default=False)


@contextmanager
def publication_render(run_dir: Path):
    """Разрешение относится только к одной сборке, не передаётся другому потоку или процессу."""
    from newsagent.checks import approved_cover_run

    token = _approved.set(approved_cover_run(run_dir))
    try:
        yield
    finally:
        _approved.reset(token)


def _key() -> str:
    key = os.environ.get("KIE_API_KEY", "").strip()
    if not key:
        raise FluxUnavailable("KIE_API_KEY is empty")
    if "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ:
        raise FluxUnavailable("Kie отключена в тестах")
    if not publication_allowed():
        raise FluxUnavailable("Kie отключена в dry_run")
    if not _approved.get():
        raise ValueError("Kie требует одобренную новость активного канала")
    return key


def model_by_id(model_id: str) -> dict:
    alias = model_id.casefold().replace(" ", "").replace("-", "")
    if alias in {"chatgpt", "chatgptimages", "gptimage"}:
        return MODELS[2]
    if alias in {"nanobanana", "nanobanan"}:
        return MODELS[1]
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
    write_json(path, {"id": spec["id"], "label": spec["label"]})
    return spec


def _model() -> str:
    return pick_model("").get("id") or MODEL


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {_key()}"}


class _IncompleteResponse(FluxUnavailable):
    """Оборванный ответ сервиса. Можно повторять только GET."""


def _response_data(response: httpx.Response, operation: str) -> dict:
    try:
        payload = response.json()
    except ValueError:
        raise _IncompleteResponse(f"{operation}: invalid JSON") from None
    if not isinstance(payload, dict) or "code" not in payload:
        raise _IncompleteResponse(f"{operation}: missing response code")
    if payload["code"] != 200 or (operation == "upload" and not payload.get("success")):
        raise FluxUnavailable(payload.get("msg") or f"{operation} failed")
    if not isinstance(payload.get("data"), dict):
        raise _IncompleteResponse(f"{operation}: missing response data")
    return payload["data"]


def upload_image(path: Path) -> str:
    with path.open("rb") as handle:
        response = httpx.post(
            f"{UPLOAD}/api/file-stream-upload",
            headers=_auth(),
            files={"file": (path.name, handle, mimetypes.guess_type(path.name)[0] or "image/jpeg")},
            data={"uploadPath": "newsagent", "fileName": f"{time.time_ns()}-{path.name}"},
            timeout=60,
        )
    response.raise_for_status()
    data = _response_data(response, "upload")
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
    if len(prompt) > 20000:
        raise ValueError("Kie prompt exceeds limit")
    payload = {
        "prompt": prompt,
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
    task_id = _response_data(response, "createTask").get("taskId")
    if not isinstance(task_id, str) or not task_id.strip():
        raise FluxUnavailable("createTask returned no taskId")
    return task_id.strip()


# Kie удаляет загруженные файлы через 24 часа.
REFERENCE_TTL = 20 * 3600


def upload_reference_cached(reference: Path) -> str:
    """Смена стиля не вытесняет другие файлы. Два параллельных слота делят одну загрузку."""
    cache_path = reference.with_name(f".{reference.name}.reference_url_cache.json")
    digest = hashlib.sha256(reference.read_bytes()).hexdigest()
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock(cache_path.with_suffix(".lock")))
        except OSError:
            # Каталог с ресурсами может быть доступен только на чтение.
            return upload_image(reference)
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            age = time.time() - float(cached["uploaded_at"])
            if cached["hash"] == digest and cached.get("url") and 0 <= age < REFERENCE_TTL:
                return str(cached["url"])
        except (OSError, ValueError, TypeError, KeyError):
            pass
        url = upload_image(reference)
        try:
            write_json(cache_path, {"hash": digest, "url": url, "uploaded_at": time.time()})
        except OSError:
            pass
        return url


def _read_url(url: str, **kwargs) -> httpx.Response:
    """Повтор безопасен только для чтения статуса или скачивания готового файла."""
    for attempt in range(3):
        try:
            response = httpx.get(url, **kwargs)
            response.raise_for_status()
            return response
        except httpx.HTTPStatusError as exc:
            if attempt == 2 or exc.response.status_code not in {408, 429, 500, 502, 503, 504}:
                raise
        except httpx.TransportError:
            if attempt == 2:
                raise
        time.sleep(1 + attempt)
    raise FluxUnavailable("download failed")


def _result_url(data: dict) -> str:
    raw = data.get("resultJson")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        raise _IncompleteResponse("invalid result JSON") from None
    urls = parsed.get("resultUrls") if isinstance(parsed, dict) else None
    if not isinstance(urls, list) or not urls or not isinstance(urls[0], str) or not urls[0].strip():
        raise _IncompleteResponse("result has no image")
    return urls[0].strip()


def _wait(task_id: str, timeout: float = 240) -> str:
    deadline = time.monotonic() + timeout
    delay = 2.5
    incomplete = 0
    while time.monotonic() < deadline:
        response = _read_url(
            f"{API}/api/v1/jobs/recordInfo",
            headers=_auth(),
            params={"taskId": task_id},
            timeout=30,
        )
        try:
            data = _response_data(response, "recordInfo")
            state = data.get("state")
            if not state:
                raise _IncompleteResponse("missing generation state")
            if state == "success":
                return _result_url(data)
            if state == "fail":
                raise FluxUnavailable(data.get("failMsg") or "generation failed")
            incomplete = 0
        except _IncompleteResponse:
            incomplete += 1
            if incomplete >= 3:
                raise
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


def _input_key(photo: Path, prompt: str, spec: dict, size: int, reference: Path | None = None) -> str:
    digest = hashlib.sha256()
    if reference is not None:
        digest.update(reference.read_bytes())
    digest.update(photo.read_bytes())
    digest.update(prompt.encode())
    digest.update(str(spec.get("id") or "").encode())
    digest.update(str(size).encode())
    return digest.hexdigest()


def _save_card(result_url: str, dest: Path, size: int) -> None:
    response = _read_url(result_url, timeout=60, follow_redirects=True)
    with Image.open(io.BytesIO(response.content)) as original:
        # Результат для плотной инфографики должен быть близок к запрошенному 1K.
        # Растягивание превью 600×600 до 1080 не восстанавливает мелкий шрифт.
        if min(original.size) < min(size, 960) or abs(original.width / original.height - 1) > 0.02:
            raise ValueError("Kie returned a small or non-square image")
        # Не отрезать крайние ячейки таблицы и рамку при расхождении в несколько пикселей.
        image = ImageOps.exif_transpose(original).convert("RGB")
        fitted = image.resize((size, size), Image.Resampling.LANCZOS)
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_suffix(".part.jpg")
    fitted.save(temporary, quality=95, subsampling=0)
    temporary.replace(dest)


def _render_once(
    photo: Path,
    reference: Path | None,
    prompt: str,
    dest: Path,
    wait_timeout: float = ATTEMPT_WAIT,
    size: int = OUT,
    model: dict | None = None,
) -> dict:
    """Блокировка охватывает чтение журнала, отправку и сохранение ответа Kie."""
    source_hash = hashlib.sha256(photo.read_bytes()).hexdigest()
    with job_log(dest, source_hash) as log:
        return _render_locked(log, source_hash, photo, reference, prompt, dest, wait_timeout, size, model)


def _temporary_read_error(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {408, 429, 500, 502, 503, 504}
    return isinstance(exc, (httpx.TransportError, _IncompleteResponse))


def _receive_card(task_id: str, dest: Path, size: int, wait_timeout: float) -> None:
    """Повторяем только чтение известного ID, в пределах исходного бюджета ожидания."""
    deadline = time.monotonic() + wait_timeout
    for attempt in range(2):
        result_url = None
        try:
            result_url = _wait(task_id, timeout=max(0, deadline - time.monotonic()))
            _save_card(result_url, dest, size)
            return
        except httpx.HTTPError as exc:
            # Временная ссылка на готовый файл могла истечь. Новую даёт recordInfo.
            expired = (result_url is not None and isinstance(exc, httpx.HTTPStatusError)
                       and exc.response.status_code in {403, 404, 410})
            if attempt or not (expired or _temporary_read_error(exc)) or deadline - time.monotonic() < 10:
                raise
            time.sleep(2)


def _render_locked(log: JobLog, source_hash: str, photo: Path, reference: Path | None, prompt: str,
                   dest: Path, wait_timeout: float, size: int, model: dict | None) -> dict:
    spec = model or pick_model(str(photo))
    key = _input_key(photo, prompt, spec, size, reference)
    job = log.previous
    meta = {
        "width": size,
        "height": size,
        "model": spec["id"],
        "model_label": spec["label"],
        "resolution": CARD_RESOLUTION,
    }
    # Отредактировать подпись можно, подменить исходную фотографию уже оплаченной задачи нельзя.
    if job.get("source_hash", source_hash) != source_hash:
        raise ValueError("Kie job belongs to another photo")
    state = {**meta, "input_key": job.get("input_key") or key, "source_hash": source_hash}
    task_id = str(job.get("task_id") or "")
    # При смене текста, стиля или данных уже оплаченное изображение нельзя использовать с новым заданием.
    if (reference is not None or log.keys) and job and job.get("input_key") != key:
        raise ValueError("Kie task was created with different layout or data")
    if task_id and job.get("status") == "success" and (dest.is_file() or log.reuse_card(dest)):
        if job.get("card_hash") and job["card_hash"] != hashlib.sha256(dest.read_bytes()).hexdigest():
            raise ValueError("Kie result file changed")
        return {**meta, "task_id": task_id}
    if task_id and job.get("status") == "invalid_card":
        raise ValueError("Kie returned an invalid card")
    if task_id and job.get("status") == "fail":
        raise FluxUnavailable(str(job.get("error") or "generation failed"))
    if not task_id:
        if job.get("status") == "creating":
            raise FluxUnavailable("previous Kie task was not recorded")
        if _approved.get():
            _key()  # тесты и пробные запуски не пишут даже в служебную ветку
            reserve_job(log)
        urls = [upload_reference_cached(reference)] if reference is not None else []
        urls.append(upload_image(photo))
        log.save({**state, "status": "creating"})
        task_id = _create_task(urls, prompt, model=spec)
        log.save({**state, "task_id": task_id, "status": "pending"})
    try:
        _receive_card(task_id, dest, size, wait_timeout)
        card_hash = hashlib.sha256(dest.read_bytes()).hexdigest()
        if job.get("card_hash") and job["card_hash"] != card_hash:
            dest.unlink(missing_ok=True)
            raise ValueError("Kie result file changed")
    except (ValueError, OSError, Image.DecompressionBombError) as exc:
        # При сбое между записью задания и design.json повтор не должен
        # превратить брак изображения в разрешение на публикацию исходника.
        log.save({**state, "task_id": task_id, "status": "invalid_card", "error": type(exc).__name__})
        raise
    except Exception as exc:
        if not (timeout_error(str(exc)) or _temporary_read_error(exc)):
            error = type(exc).__name__ if isinstance(exc, httpx.HTTPError) else str(exc)[:300]
            log.save({**state, "task_id": task_id, "status": "fail", "error": error})
        raise
    log.save({**state, "task_id": task_id, "status": "success", "card_hash": card_hash})
    return {**meta, "task_id": task_id}


def render_infographic(
    photo: Path,
    reference: Path,
    prompt: str,
    dest: Path,
    side: int,
    model: dict | None = None,
) -> dict:
    """Одна перерисовка инфографики. Второй платный вызов на ту же картинку не открывается."""
    return _render_once(photo, reference, prompt, dest, size=side, wait_timeout=RENDER_BUDGET, model=model)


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
    rows = "\n".join(f"- «{item['src']}» → «{item['ru']}»" for item in pairs)
    return "\n".join(
        [
            "Это спортивная инфографика. Нужен точный перевод надписей на русский, а не новая картинка.",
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
    source_hash = hashlib.sha256(photo.read_bytes()).hexdigest()
    with job_log(dest, source_hash) as log:
        return _translate_locked(log, photo, pairs, dest, budget)


def _translate_locked(log: JobLog, photo: Path, pairs: list[dict], dest: Path, budget: float) -> dict:
    with Image.open(photo) as image:
        width, height = image.size
    aspect = nearest_aspect(width, height)
    prompt = translation_prompt(pairs)
    if len(prompt) > 20000:
        raise ValueError("translation list exceeds Kie prompt limit")
    remaining = budget
    if remaining < 30:
        raise FluxUnavailable("translation budget exhausted")
    spec = model_by_id(MODEL)
    key = _input_key(photo, prompt, spec, 0)
    job = log.previous
    if job and (job.get("input_key") != key or job.get("status") == "invalid_card"):
        raise ValueError("Kie: conflicting translation request")
    task_id = str(job.get("task_id") or "")
    if job.get("status") == "fail" and task_id:
        raise FluxUnavailable(str(job.get("error") or "translation failed"))
    if job.get("status") == "creating" and not task_id:
        raise FluxUnavailable("previous Kie task was not recorded")
    if not task_id:
        urls = [upload_image(photo)]
        log.save({"status": "creating", "input_key": key, "model": spec["id"]})
        task_id = _create_task(
            urls,
            prompt,
            aspect_ratio=aspect,
            resolution=TRANSLATE_RESOLUTION,
            model=spec,
        )
        log.save({"task_id": task_id, "input_key": key, "status": "pending", "model": spec["id"]})
    try:
        result_url = _wait(task_id, timeout=min(ATTEMPT_WAIT * 1.5, remaining))
        response = httpx.get(result_url, timeout=60, follow_redirects=True)
        response.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.open(io.BytesIO(response.content)).convert("RGB").save(dest, quality=94, subsampling=0)
    except Exception as exc:
        if not timeout_error(str(exc)):
            log.save({"task_id": task_id, "input_key": key, "status": "fail", "error": str(exc)[:300], "model": spec["id"]})
        raise
    log.save({"task_id": task_id, "input_key": key, "status": "success", "model": spec["id"]})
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
