"""Считаем именно POST createTask. Отдельно отслеживаем опрос task_id."""
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from newsagent import flux, runtime
from newsagent.runtime import read_json, write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import open_post

URL = "https://t.me/SportsFeed/123"


@pytest.fixture
def transport(monkeypatch):
    posts, waits = [], []
    lock = threading.Lock()

    def post(url, **kwargs):
        with lock:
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


def test_same_news_in_different_profiles_not_blocked(tmp_path, transport):
    posts, _ = transport
    football = tmp_path / "memory/runs/first"
    other = tmp_path / "memory/profiles/club/runs/first"
    assert _render(football)["task_id"] == _render(football)["task_id"] == "task-1"
    assert _render(other)["task_id"] == _render(other)["task_id"] == "task-2"
    assert len(posts) == 2


def test_replacement_allowed_on_replaced_json_without_slot_flag(tmp_path):
    from newsagent.kie_jobs import replacement_allowed

    run = tmp_path / "slot-b"
    run.mkdir()
    write_json(run / "replaced.json", {"attempt": 2})
    assert replacement_allowed(run)


def test_adopt_slot_receipt_accepts_creating_without_task_id(tmp_path):
    import hashlib

    from newsagent.kie_jobs import adopt_slot_receipt, slot_receipt, story_keys

    runs = tmp_path / "memory/runs"
    folder = runs / "2210"
    folder.mkdir(parents=True)
    write_json(folder / "slot-plan.json", {"publish_at": "2026-12-27T22:10:00+03:00"})
    write_json(folder / "story.json", {"url": "https://t.me/sportexpress/85923", "title": "News"})
    photo = b"source"
    (folder / "photo.jpg").write_bytes(photo)
    sh = hashlib.sha256(photo).hexdigest()
    keys = story_keys(read_json(folder / "story.json"), sh)
    slot = slot_receipt(folder)
    assert slot is not None
    write_json(slot, {"status": "creating", "story_key": keys[0], "source_hash": sh})
    assert adopt_slot_receipt(folder, sh)
    mirrored = read_json(folder / "kie-job.json")
    assert mirrored["status"] == "creating"
    assert mirrored["story_key"] == keys[0]


def test_adopt_slot_receipt_restores_task_without_new_create(tmp_path, transport):
    import hashlib

    from newsagent.kie_jobs import adopt_slot_receipt

    posts, _ = transport
    runs = tmp_path / "memory/runs"
    folder = runs / "2030"
    write_json(folder / "slot-plan.json", {"publish_at": "2026-12-26T20:30:00+03:00"})
    job = _render(folder)
    (folder / "kie-job.json").unlink()
    sh = hashlib.sha256(b"source").hexdigest()
    assert adopt_slot_receipt(folder, sh)
    assert read_json(folder / "kie-job.json")["task_id"] == job["task_id"]
    dest = folder / "designed.jpg"
    dest.unlink()
    _render(folder)
    assert len(posts) == 1 and dest.is_file()


def test_adopt_story_receipt_copies_pending_sibling_task(tmp_path):
    import hashlib

    from newsagent.kie_jobs import adopt_story_receipt, story_keys

    photo = b"source"
    runs = tmp_path / "memory/runs"
    donor = runs / "1630"
    donor.mkdir(parents=True)
    write_json(donor / "story.json", {"url": "https://t.me/s/foot/1", "title": "News"})
    (donor / "photo.jpg").write_bytes(photo)
    sh = hashlib.sha256(photo).hexdigest()
    keys = story_keys(read_json(donor / "story.json"), sh)
    write_json(
        donor / "kie-job.json",
        {"task_id": "task-pending", "status": "pending", "story_key": keys[0], "source_hash": sh},
    )
    run = runs / "1800"
    run.mkdir()
    write_json(run / "story.json", read_json(donor / "story.json"))
    assert adopt_story_receipt(run, sh)
    mirrored = read_json(run / "kie-job.json")
    assert mirrored["task_id"] == "task-pending"
    assert mirrored["status"] == "pending"


def test_adopt_story_receipt_from_sibling_slot(tmp_path, transport):
    import hashlib

    from newsagent.kie_jobs import adopt_story_receipt

    photo = b"source"
    runs = tmp_path / "memory/runs"
    _render(runs / "1630", photo=photo)
    donor = runs / "1630"
    run = runs / "1800"
    run.mkdir(parents=True)
    write_json(run / "story.json", read_json(donor / "story.json"))
    (run / "photo.jpg").write_bytes(photo)
    sh = hashlib.sha256(photo).hexdigest()
    ledger = tmp_path / "memory/kie-jobs"
    for path in ledger.glob("*.json"):
        path.unlink()
    assert adopt_story_receipt(run, sh)
    assert read_json(run / "kie-job.json")["task_id"] == "task-1"
    assert (run / "designed.jpg").read_bytes() == b"card"
