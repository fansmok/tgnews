"""Считаем именно POST createTask. Отдельно отслеживаем опрос task_id."""
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from newsagent import flux, kie_jobs, runtime
from newsagent.runtime import read_json, write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import open_post

URL = "https://t.me/SportsFeed/123"
REDIS = "https://redis.example.test"


@pytest.fixture
def transport(monkeypatch):
    posts, waits = [], []
    reserved = set()
    lock = threading.Lock()

    def post(url, **kwargs):
        with lock:
            if url == REDIS:
                command = kwargs["json"]
                assert command[0] == "MSETNX" and kwargs["headers"]["Authorization"] == "Bearer test"
                assert URL not in str(command) and "Кубок" not in str(command)
                keys = set(command[1::2])
                result = int(not reserved.intersection(keys))
                if result:
                    reserved.update(keys)
                data = {"result": result}
            else:
                assert url == flux.API + "/api/v1/jobs/createTask"
                posts.append(kwargs["json"])
                data = {"code": 200, "data": {"taskId": f"task-{len(posts)}"}}
        return httpx.Response(200, request=httpx.Request("POST", url), json=data)

    def wait(task_id, timeout):
        waits.append(task_id)
        return "mock-result"

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(flux, "_auth", lambda: {})
    monkeypatch.setattr(flux, "upload_reference_cached", lambda _: "reference")
    monkeypatch.setattr(flux, "upload_image", lambda _: "news")
    monkeypatch.setattr(flux, "_wait", wait)
    monkeypatch.setattr(flux, "_save_card", lambda url, dest, size: dest.write_bytes(b"card"))
    return posts, waits


def _render(folder, *, url=URL, title="Кубок уехал в Самару", photo=b"source", prompt="Кубок", spec=1,
            board=False, barrier=None):
    write_json(folder / "story.json", {"url": url, "title": title})
    src, ref, dest = folder / "photo.jpg", folder / "ref.jpg", folder / "designed.jpg"
    src.write_bytes(photo)
    ref.write_bytes(b"reference")
    if barrier:
        barrier.wait(timeout=10)
    if board:
        return flux.render_infographic(src, ref, prompt, dest, 1080, model=flux.MODELS[spec])
    return flux.render_card(src, ref, prompt, dest, model=flux.MODELS[spec])


@pytest.mark.parametrize("board", [False, True])
def test_two_slots_one_post_even_with_different_urls(tmp_path, transport, board):
    posts, waits = transport
    barrier = threading.Barrier(2)
    runs = tmp_path / "memory/runs"
    with ThreadPoolExecutor(2) as workers:
        a = workers.submit(_render, runs / "2030", barrier=barrier, board=board)
        b = workers.submit(_render, runs / "2100", url="http://telegram.me/s/sportsfeed/123/?single#p",
                           title="Редакция уточнила заголовок", barrier=barrier, board=board)
        assert a.result()["task_id"] == b.result()["task_id"] == "task-1"
    assert len(posts) == 1 and waits == ["task-1"]
    assert read_json(runs / "2030/kie-job.json")["task_id"] == read_json(runs / "2100/kie-job.json")["task_id"]


def test_after_pruning_changes_never_open_second_job(tmp_path, transport):
    posts, _ = transport
    runs = tmp_path / "memory/runs"
    _render(runs / "old")
    shutil.rmtree(runs / "old")
    for options in ({"prompt": "Новый текст"}, {"spec": 2}, {"board": True}, {"photo": b"new"}):
        with pytest.raises(ValueError):
            _render(runs / next(iter(options)), **options)
    assert _render(runs / "new")["task_id"] == "task-1"
    assert len(posts) == 1


def test_relay_same_picture_other_news_and_private_channels(tmp_path, transport):
    posts, _ = transport
    runs = tmp_path / "memory/runs"
    _render(runs / "a", url="tgpost://private/opaque/42")
    _render(runs / "b", url="tgpost://private/opaque/42", title="Уточнение")
    _render(runs / "c", url="https://t.me/relay/67")
    assert len(posts) == 1
    _render(runs / "d", url="https://t.me/relay/68", title="Капитан продлил контракт")
    assert len(posts) == 2


def test_lost_post_response_never_retried_in_other_run(tmp_path, transport, monkeypatch):
    posts, _ = transport

    def lost(url, **kwargs):
        posts.append(url)
        raise httpx.ReadTimeout("lost response")

    monkeypatch.setattr(httpx, "post", lost)
    with pytest.raises(httpx.ReadTimeout):
        _render(tmp_path / "runs/a")
    shutil.rmtree(tmp_path / "runs/a")
    with pytest.raises(flux.FluxUnavailable, match="not recorded"):
        _render(tmp_path / "runs/b")
    assert len(posts) == 1


def test_timeout_after_receipt_resumes_only_task_id(tmp_path, transport, monkeypatch):
    posts, waits = transport
    with monkeypatch.context() as patch:
        def timeout(*a, **kw):
            raise flux.FluxUnavailable("timed out")
        patch.setattr(flux, "_wait", timeout)
        with pytest.raises(flux.FluxUnavailable):
            _render(tmp_path / "runs/a")
    assert _render(tmp_path / "runs/b")["task_id"] == "task-1"
    assert len(posts) == 1 and waits == ["task-1"]


@pytest.mark.parametrize("fresh", [True, False])
def test_legacy_receipt_across_slots_and_fresh(tmp_path, transport, monkeypatch, fresh):
    posts, _ = transport
    runs = tmp_path / "memory/runs"
    old = runs / "R-20261223-2030-reg"
    _render(old)
    receipt = read_json(old / "kie-job.json")
    receipt.pop("story_key")
    write_json(old / "kie-job.json", receipt)
    shutil.rmtree(tmp_path / "memory/kie-jobs")  # имитация версии до обновления
    if fresh:
        monkeypatch.setattr(open_post, "repo_root", lambda: tmp_path)
        monkeypatch.setattr(open_post, "now_msk", lambda: runtime.parse_iso("2026-12-23T18:00:00+03:00"))
        monkeypatch.setattr(sys, "argv", ["open_post", "--publish-at", "2026-12-23T20:30:00+03:00", "--fresh"])
        assert open_post.main() == 0 and not (old / "kie-job.json").exists()
    assert _render(runs / "next")["task_id"] == "task-1"
    assert len(posts) == 1


def _cloud(monkeypatch):
    monkeypatch.setenv("KIE_REDIS_REST_URL", REDIS)
    monkeypatch.setenv("KIE_REDIS_REST_TOKEN", "test")


def test_clean_vms_one_remote_reservation_per_profile(tmp_path, transport, monkeypatch):
    _cloud(monkeypatch)
    posts, _ = transport
    barrier = threading.Barrier(2)
    with ThreadPoolExecutor(2) as workers:
        futures = [workers.submit(_render, tmp_path / vm / "memory/runs/news", barrier=barrier)
                   for vm in ("vm1", "vm2")]
        denied = [job.exception() for job in futures if job.exception()]
    assert len(denied) == 1 and "already reserved" in str(denied[0]) and len(posts) == 1
    monkeypatch.setattr(kie_jobs, "profile_id", lambda: "hockey")
    assert _render(tmp_path / "vm3/memory/profiles/hockey/runs/news")["task_id"] == "task-2"


@pytest.mark.parametrize("fault", ["incomplete", "timeout", "bad_response", "error"])
def test_broken_shared_guard_blocks_post(tmp_path, transport, monkeypatch, fault):
    _cloud(monkeypatch)
    if fault == "incomplete":
        monkeypatch.setenv("KIE_REDIS_REST_TOKEN", "")

    def broken(url, **kwargs):
        assert url == REDIS
        if fault == "timeout":
            raise httpx.ReadTimeout("unavailable")
        data = {"error": "denied"} if fault == "error" else {"result": True}
        return httpx.Response(200, request=httpx.Request("POST", url), json=data)

    monkeypatch.setattr(httpx, "post", broken)
    with pytest.raises(flux.FluxUnavailable):
        _render(tmp_path / "runs/news")


def test_audit_distinguishes_two_receipts_from_two_tasks(tmp_path, transport):
    from audit_kie import audit
    runs = tmp_path / "runs"
    _render(runs / "a")
    _render(runs / "b")
    assert audit(tmp_path) == {"stories": 1, "duplicates": 0, "unreadable": 0,
                               "latest_tasks": 1, "latest_unconfirmed": 0}
    write_json(runs / "b/kie-job.json", {"task_id": "different", "status": "pending"})
    assert audit(tmp_path)["duplicates"] == 1 and audit(tmp_path)["latest_tasks"] == 2


def test_audit_unknown_is_not_proof_of_zero_charges(tmp_path):
    from audit_kie import audit
    assert audit(tmp_path)["stories"] == 0
    write_json(tmp_path / "runs/news/story.json", {"url": URL})
    write_json(tmp_path / "runs/news/kie-job.json", {"status": "creating"})
    assert audit(tmp_path)["latest_unconfirmed"] == 1


def test_redis_configuration_check_makes_no_writes(monkeypatch):
    _cloud(monkeypatch)
    operations = []

    def ping(url, **kwargs):
        operations.append(kwargs["json"])
        return httpx.Response(200, request=httpx.Request("POST", url), json={"result": "PONG"})

    monkeypatch.setattr(httpx, "post", ping)
    assert kie_jobs.check_redis(connect=False) and not operations
    assert kie_jobs.check_redis(connect=True) and operations == [["PING"]]
