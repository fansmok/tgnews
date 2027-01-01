"""Одна попытка createTask на новость и на минуту выпуска в пределах профиля."""
from __future__ import annotations

import hashlib
import os
import re
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from newsagent.memory import canonical_url
from newsagent.runtime import MSK, file_lock, iso, memory_dir, parse_iso, read_json, repo_root, utc_now, write_json


class FluxUnavailable(RuntimeError):
    pass


class SlotSpent(FluxUnavailable):
    """Лимит этой минуты израсходован на предыдущий сюжет."""


def _ledger(run: Path) -> Path:
    memory = run.parent.parent if run.parent.name == "runs" else memory_dir(repo_root())
    return memory / "kie-jobs"


def slot_receipt(run: Path) -> Path | None:
    path = run / "slot-plan.json"
    if not path.is_file():
        return None
    minute = parse_iso(read_json(path)["publish_at"]).astimezone(MSK).strftime("%Y%m%d-%H%M")
    return _ledger(run) / "slots" / f"{minute}.json"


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


def _read(path: Path) -> dict:
    try:
        job = read_json(path)
    except (OSError, ValueError) as exc:
        raise FluxUnavailable("cannot read previous Kie task") from exc
    if not isinstance(job, dict) or not (job.get("task_id") or job.get("status") == "creating"):
        raise FluxUnavailable("invalid previous Kie task")
    return job


def is_replacement(run: Path, story: dict, source_hash: str) -> bool:
    """Для замены пропускаем сборку промпта. Окончательный контроль остаётся под блокировкой."""
    slot = slot_receipt(run)
    if not slot or not slot.exists():
        return False
    paid = _read(slot)
    keys = story_keys(story, source_hash)
    if paid.get("story_key") in keys:
        return False
    # Перепечатка уже оплаченного сюжета должна пройти проверку его старой задачи.
    return not any((_ledger(run) / f"{key}.json").exists() for key in keys)


def replacement_allowed(run: Path) -> bool:
    """Конкурирующий запуск не становится заменой, пока владелец не отказался от сюжета."""
    slot = slot_receipt(run)
    if slot and slot.is_file():
        try:
            if _read(slot).get("replacement_run") == run.name:
                return True
        except FluxUnavailable:
            pass
    rep = run / "replaced.json"
    if rep.is_file():
        try:
            return int(read_json(rep).get("attempt") or 0) >= 1
        except (OSError, ValueError, TypeError):
            pass
    return False


@dataclass
class JobLog:
    local: Path
    keys: tuple[str, ...]
    paths: list[Path]
    previous: dict
    slot: Path | None = None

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
        if self.slot:
            # --fresh стирает исходный выпуск. Сохраняем название у оплаченной задачи, не у замены.
            title = self.previous.get("generated_for") or _artifact(self.local.parent, "copy").get("title")
            if title:
                record["generated_for"] = _note(str(title))
        if self.keys:
            record["story_key"] = self.keys[0]
        if payload["status"] == "creating" and self.previous:
            raise ValueError("Kie: story already reserved")
        # До createTask фиксируем оба резерва. Потеря ответа не возвращает попытку.
        if self.slot:
            write_json(self.slot, record)
        for path in [*self.paths, self.local]:
            write_json(path, record)
        self.previous = record


def preserve_legacy_job(run: Path) -> None:
    """При замене сюжета сохранить квитанцию, даже если её писала старая версия."""
    local = run / "kie-job.json"
    if local.is_file() and (run / "story.json").is_file():
        job = _read(local)
        slot = slot_receipt(run)
        if "story_key" not in job or (slot and not slot.is_file()):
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


def _mirror_receipt(run: Path, keys: tuple[str, ...], job: dict, *, donor: Path | None = None) -> None:
    write_json(run / "kie-job.json", {**job, "story_key": keys[0]})
    ledger = _ledger(run)
    for key in keys:
        write_json(ledger / f"{key}.json", {**job, "story_key": key})
    if not donor:
        return
    cover = donor / "designed.jpg"
    card_hash = job.get("card_hash")
    if not card_hash or not cover.is_file():
        return
    data = cover.read_bytes()
    if hashlib.sha256(data).hexdigest() == card_hash:
        dest = run / "designed.jpg"
        temporary = dest.with_suffix(".part.jpg")
        temporary.write_bytes(data)
        temporary.replace(dest)


def _adoptable_job(job: dict) -> bool:
    """Квитанция с task_id или creating — общая оплата, повторный reserve не нужен."""
    return bool(job.get("task_id") or job.get("status") == "creating")


def adopt_kie_receipt(run: Path, source_hash: str, *, wait: bool = False) -> bool:
    """Вернуть локальную квитанцию из журнала, слота или соседа; при wait — дождаться записи."""
    testing = "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ
    if wait:
        attempts, delay = (2, 0) if testing else (24, 5)
    else:
        attempts, delay = 1, 0
    for attempt in range(attempts):
        if adopt_story_receipt(run, source_hash) or adopt_slot_receipt(run, source_hash):
            return True
        if delay and attempt + 1 < attempts:
            time.sleep(delay)
    return False


def adopt_slot_receipt(run: Path, source_hash: str) -> bool:
    """Оплаченная минута в git, а квитанция ещё в слоте или у соседа с той же отложкой."""
    story_path = run / "story.json"
    if not story_path.is_file():
        return False
    keys = story_keys(read_json(story_path), source_hash)
    slot = slot_receipt(run)
    candidates: list[tuple[Path, Path | None]] = []
    if slot and slot.is_file():
        candidates.append((slot, run))
    publish_at = _artifact(run, "slot-plan").get("publish_at")
    if publish_at and run.parent.name == "runs":
        for plan_path in run.parent.glob("*/slot-plan.json"):
            sibling = plan_path.parent
            if sibling == run:
                continue
            try:
                if read_json(plan_path).get("publish_at") != publish_at:
                    continue
            except (OSError, ValueError):
                continue
            other_slot = slot_receipt(sibling)
            if other_slot and other_slot.is_file():
                candidates.append((other_slot, sibling))
    for path, donor in candidates:
        try:
            job = _read(path)
        except FluxUnavailable:
            continue
        if not _adoptable_job(job) or job.get("story_key") not in keys:
            continue
        _mirror_receipt(run, keys, job, donor=donor if donor != run else None)
        return True
    return False


def adopt_story_receipt(run: Path, source_hash: str) -> bool:
    """Общая бронь сюжета в git есть, локальная квитанция могла остаться в другом слоте."""
    story_path = run / "story.json"
    if not story_path.is_file():
        return False
    keys = story_keys(read_json(story_path), source_hash)
    ledger = _ledger(run)
    for key in keys:
        path = ledger / f"{key}.json"
        if not path.is_file():
            continue
        job = _read(path)
        stored = job.get("source_hash")
        if stored and stored != source_hash:
            continue
        if _adoptable_job(job):
            _mirror_receipt(run, keys, job)
            return True
    for path in run.parent.glob("*/kie-job.json"):
        sibling = path.parent
        if sibling == run or not (sibling / "story.json").is_file():
            continue
        try:
            data = read_json(sibling / "story.json")
            job = _read(path)
        except (OSError, ValueError, FluxUnavailable):
            continue
        if story_keys(data, "")[0] not in keys:
            continue
        if job.get("source_hash", source_hash) != source_hash:
            continue
        if not _adoptable_job(job):
            continue
        _mirror_receipt(run, keys, job, donor=sibling)
        return True
    return False


@contextmanager
def job_log(dest: Path, source_hash: str):
    run = dest.parent
    local = run / "kie-job.json"
    with ExitStack() as locks:
        locks.enter_context(file_lock(run / ".kie.lock"))
        keys = ()
        paths = []
        slot = slot_receipt(run)
        if slot:
            locks.enter_context(file_lock(slot.with_suffix(".lock")))
        story_path = run / "story.json"
        if story_path.is_file():
            keys = story_keys(read_json(story_path), source_hash)
            paths = [_ledger(run) / f"{key}.json" for key in keys]
            # Единый порядок для пересекающихся наборов ключей. Другие сюжеты не ждут.
            for path in sorted(paths):
                locks.enter_context(file_lock(path.with_suffix(".lock")))
        elif slot or run.parent.name == "runs":
            raise ValueError("Kie: missing story.json")
        jobs = [_read(path) for path in [*paths, local] if path.exists()]
        if not jobs and run.parent.name == "runs":
            jobs.extend(_older_receipts(run, keys))
        if slot and slot.exists():
            paid = _read(slot)
            if paid.get("story_key") not in keys:
                # Никогда не передаём файл, задачу или надписи прошлого сюжета замене.
                if not paid.get("task_id") or not any(j.get("task_id") == paid["task_id"] for j in jobs):
                    raise SlotSpent("Kie: slot budget spent")
            jobs.append(paid)
        if len({job["task_id"] for job in jobs if job.get("task_id")}) > 1:
            raise ValueError("Kie: conflicting previous tasks")
        # После аварии одна копия может остаться в creating или pending.
        rank = {"creating": 0, "pending": 1, "success": 2, "fail": 3, "invalid_card": 4}
        previous = max(jobs, key=lambda job: rank.get(job.get("status"), 1), default={})
        # Переиспользование из другой минуты не списывает попытку новой.
        owns_slot = slot and (not previous or slot.is_file() or local.is_file())
        journal = JobLog(local, keys, paths, previous, slot if owns_slot else None)
        if previous:
            # Сюда попадает и старый kie-job.json, созданный до появления журнала.
            if journal.slot and not journal.slot.exists():
                write_json(journal.slot, {**previous, "story_key": keys[0]})
            targets = [local]
            if paths:
                targets.append(paths[0])
                if previous.get("source_hash") == source_hash:
                    targets.extend(paths[1:])
            for path in targets:
                if not path.exists():
                    write_json(path, previous)
        yield journal


def _note(text: str) -> str:
    from newsagent.difficulties import SECRET_MARKERS

    text = re.sub(r"(?i)(?:https?://|tg\w*://|t\.me/)\S+|-100\d{7,}", "…", text)
    return "скрыто" if SECRET_MARKERS.search(text) else " ".join(text.split())[:130]


def _artifact(run: Path, name: str) -> dict:
    path = run / (name + ".json")
    try:
        value = read_json(path)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def record_replacement(run: Path) -> None:
    """Оставить причину до --fresh, даже если следующим будет уже третий сюжет."""
    slot = slot_receipt(run)
    if not slot or not (run / "story.json").is_file():
        return
    story = _artifact(run, "story")
    job = _artifact(run, "kie-job")
    critic = _artifact(run, "critic")
    result = _artifact(run, "publish-result")
    design = _artifact(run, "design")
    machine = _artifact(run, "machine")
    if result.get("status"):
        reason = "publish: " + result["status"]
    elif critic.get("verdict") in {"REJECT", "REWORK"}:
        reason = "critic: " + (" / ".join(critic.get("issues") or []) or critic["verdict"])
    elif design.get("status") == "fail":
        reason = "design: " + (design.get("flux_error") or "ошибка обложки")
    elif _artifact(run, "photo-review").get("issues"):
        reason = "photo: " + " / ".join(_artifact(run, "photo-review")["issues"])
    else:
        failed = [k for k, v in machine.get("checks", {}).items() if v.get("status") == "FAIL"]
        reason = "machine: " + (", ".join(failed) or "проверка не завершена")
    title = _artifact(run, "copy").get("title") or story.get("title") or ""
    entry = {"title": _note(title), "reason": _note(reason), "kie": job.get("status") or "none"}
    path = slot.parent.parent / "history" / slot.name
    with file_lock(path.with_suffix(".lock")):
        history = read_json(path) if path.exists() else []
        if entry not in history:
            write_json(path, [*history, entry])
    if (job.get("story_key") and slot.is_file()
            and (critic.get("verdict") in {"REJECT", "REWORK"} or machine.get("status") == "FAIL"
                 or design.get("status") == "fail"
                 or result.get("status") in {"duplicate", "refused"})):
        with file_lock(slot.with_suffix(".lock")):
            paid = _read(slot)
            if paid.get("story_key") == job["story_key"] and paid.get("started_at") == job.get("started_at"):
                write_json(slot, {**paid, "replacement_run": run.name})


def task_ref(task_id: str) -> str:
    """Короткая метка для сверки с кабинетом, без публикации ID."""
    return _digest("kie-task:" + task_id)[:16]


def task_summary(job: dict) -> dict:
    row = {"kie": job.get("status") or "none"}
    if job.get("task_id"):
        row["task_ref"] = task_ref(str(job["task_id"]))
    if job.get("generated_for"):
        row["generated_for"] = _note(str(job["generated_for"]))
    if job.get("started_at"):
        try:
            row["started_at"] = iso(parse_iso(job["started_at"]))
        except (ValueError, TypeError):
            pass
    return row


def cover_report(runs: list[Path]) -> list[dict]:
    """Сводка по минутам за весь выпуск без ID задач и без ссылок источников."""
    rows = {}
    for run in runs:
        slot = slot_receipt(run)
        if not slot:
            continue
        path = slot.parent.parent / "history" / slot.name
        history = read_json(path) if path.exists() else []
        design = _artifact(run, "design")
        stop = _artifact(run, "cover-stop").get("status")
        local = _artifact(run, "kie-job")
        if not stop and not history and not slot.exists() and not local and design.get("fallback") != "source":
            continue
        try:
            task = task_summary(_read(slot) if slot.exists() else local)
        except (FluxUnavailable, KeyError):
            task = {"kie": "unknown"}
        row = {"publish_at": _artifact(run, "slot-plan")["publish_at"], **task}
        if stop:
            row["stopped_before_render"] = stop
        if design.get("template"):
            row["template"] = design["template"]
        if history:
            row["replaced"] = history
        if design.get("fallback") == "source":
            row["original"] = design.get("fallback_reason") or "unavailable"
            row["original_for"] = _note(str(_artifact(run, "copy").get("title") or ""))
        rows[slot.name] = row
    return list(rows.values())
