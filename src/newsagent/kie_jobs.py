"""Одна попытка createTask на исходную новость в пределах профиля."""
from __future__ import annotations

import hashlib
import os
import re
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from newsagent.memory import canonical_url
from newsagent.runtime import file_lock, memory_dir, profile_id, read_json, repo_root, utc_now, write_json


class FluxUnavailable(RuntimeError):
    pass


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def story_keys(story: dict, source_hash: str) -> tuple[str, ...]:
    """Ссылка не зависит от слота, выбранной фотографии, редакторского текста и модели."""
    url = str(story.get("url") or "").strip()
    if re.match(r"(?i)^(?:www\.)?(?:t\.me|telegram\.me)/", url):
        url = "https://" + url
    if url:
        url = canonical_url(url)
        parts = urlsplit(url)
        if parts.netloc in {"t.me", "telegram.me"}:
            path = re.sub(r"^/s/", "/", parts.path.casefold())
            url = "https://t.me" + path
    keys = [_digest("post:" + url)] if url else []
    # Точная перепечатка из второй ленты. Не склеиваем разные новости по одному фото.
    body = story.get("post_text") or " ".join(str(story.get(k) or "") for k in ("title", "summary"))
    body = " ".join(body.casefold().split())
    if source_hash and body:
        keys.append(_digest("copy:" + source_hash + ":" + body))
    if not keys:
        raise ValueError("Kie: missing story identity")
    return tuple(keys)


def redis_config() -> tuple[str, str] | None:
    url = os.environ.get("KIE_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.environ.get("KIE_REDIS_REST_TOKEN", "").strip()
    if not (url or token):
        return None
    if not token or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::\d+)?", url):
        raise FluxUnavailable("Kie: incomplete Redis REST settings")
    return url, token


def _redis_command(config: tuple[str, str], command: list[str]):
    url, token = config
    try:
        response = httpx.post(url, json=command, headers={"Authorization": f"Bearer {token}"}, timeout=10)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise FluxUnavailable("Kie: shared reservation unavailable") from exc
    if not isinstance(data, dict) or "error" in data or "result" not in data:
        raise FluxUnavailable("Kie: invalid reservation response")
    return data["result"]


def check_redis(*, connect: bool) -> bool:
    config = redis_config()
    if config and connect and _redis_command(config, ["PING"]) != "PONG":
        raise FluxUnavailable("Kie: Redis PING failed")
    return bool(config)


def _reserve_remote(keys: tuple[str, ...]) -> None:
    """Общий для чистых VM атомарный запрет. В Redis нет текста, ссылок и task_id."""
    config = redis_config()
    if not config:
        return
    command = ["MSETNX"]
    for key in keys:
        command.extend([f"tgnews:kie:{{{profile_id()}}}:{key}", "1"])
    result = _redis_command(config, command)
    if type(result) is not int or result not in (0, 1):
        raise FluxUnavailable("Kie: invalid reservation response")
    if result == 0:
        raise ValueError("Kie: story already reserved by another worker")


def _read(path: Path) -> dict:
    try:
        job = read_json(path)
    except (OSError, ValueError) as exc:
        raise FluxUnavailable("cannot read previous Kie task") from exc
    if not isinstance(job, dict) or not (job.get("task_id") or job.get("status") == "creating"):
        raise FluxUnavailable("invalid previous Kie task")
    return job


@dataclass
class JobLog:
    local: Path
    keys: tuple[str, ...]
    paths: list[Path]
    previous: dict

    def reuse_card(self, dest: Path) -> bool:
        """Не обращаться даже за статусом, если точный результат ещё есть в другом слоте."""
        expected = self.previous.get("card_hash")
        if not expected or dest.parent.parent.name != "runs":
            return False
        for path in dest.parent.parent.glob("*/designed.jpg"):
            if path == dest or path.is_symlink():
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue  # старый слот мог уже очиститься
            if hashlib.sha256(data).hexdigest() == expected:
                temporary = dest.with_suffix(".part.jpg")
                temporary.write_bytes(data)
                temporary.replace(dest)
                return True
        return False

    def save(self, payload: dict) -> None:
        record = {**payload, "started_at": self.previous.get("started_at") or utc_now().isoformat()}
        if self.keys:
            record["story_key"] = self.keys[0]
        if payload["status"] == "creating":
            if self.previous:
                raise ValueError("Kie: story already reserved")
            if self.keys:
                _reserve_remote(self.keys)
        # Сначала вне runs, затем в слоте. До обеих записей отправлять POST нельзя.
        for path in [*self.paths, self.local]:
            write_json(path, record)
        self.previous = record


def preserve_legacy_job(run: Path) -> None:
    """При замене сюжета сохранить квитанцию, даже если её писала старая версия."""
    local = run / "kie-job.json"
    if local.is_file() and (run / "story.json").is_file():
        job = _read(local)
        if "story_key" not in job:
            with job_log(run / "designed.jpg", job.get("source_hash") or ""):
                pass


def _older_receipts(run: Path, keys: tuple[str, ...]):
    """Обновление на месте. Предыдущая версия хранила квитанции только в слотах."""
    for path in run.parent.glob("*/kie-job.json"):
        story = path.parent / "story.json"
        if path.parent == run or not story.is_file():
            continue
        try:
            data = read_json(story)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("url"):
            continue
        if story_keys(data, "")[0] in keys:
            yield _read(path)


@contextmanager
def job_log(dest: Path, source_hash: str):
    run = dest.parent
    local = run / "kie-job.json"
    with ExitStack() as locks:
        locks.enter_context(file_lock(run / ".kie.lock"))
        keys = ()
        paths = []
        story_path = run / "story.json"
        if story_path.is_file():
            keys = story_keys(read_json(story_path), source_hash)
            memory = run.parent.parent if run.parent.name == "runs" else memory_dir(repo_root())
            paths = [memory / "kie-jobs" / f"{key}.json" for key in keys]
            # Единый порядок для пересекающихся наборов ключей. Другие сюжеты не ждут.
            for path in sorted(paths):
                locks.enter_context(file_lock(path.with_suffix(".lock")))
        elif run.parent.name == "runs" or redis_config():
            raise ValueError("Kie: missing story.json")
        jobs = [_read(path) for path in [*paths, local] if path.exists()]
        if not jobs and run.parent.name == "runs":
            jobs.extend(_older_receipts(run, keys))
        if len({job["task_id"] for job in jobs if job.get("task_id")}) > 1:
            raise ValueError("Kie: conflicting previous tasks")
        # После аварии одна копия может остаться в creating или pending.
        rank = {"creating": 0, "pending": 1, "success": 2, "fail": 3, "invalid_card": 4}
        previous = max(jobs, key=lambda job: rank.get(job.get("status"), 1), default={})
        journal = JobLog(local, keys, paths, previous)
        if previous:
            # Сюда попадает и старый kie-job.json, созданный до появления журнала.
            targets = [local]
            if paths:
                targets.append(paths[0])
                if previous.get("source_hash") == source_hash:
                    targets.extend(paths[1:])
            for path in targets:
                if not path.exists():
                    write_json(path, previous)
        yield journal
