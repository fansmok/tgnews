"""Две независимые машины Cursor с одним локальным тестовым origin."""
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from newsagent import kie_claims as claims


def git(path, *args):
    return subprocess.check_output(["git", *args], cwd=path, text=True).strip()


@pytest.fixture
def copies(tmp_path):
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    roots = [tmp_path / str(i) for i in range(2)]
    for root in roots:
        git(tmp_path, "init", "-q", str(root))
        git(root, "remote", "add", "origin", str(remote))
    return remote, roots


def test_only_one_fresh_machine_can_pay(copies):
    remote, roots = copies
    for n in range(3):
        barrier = Barrier(2)

        def start(root):
            barrier.wait(timeout=5)
            try:
                claims.reserve(root, "football", str(n), (f"story-{n}-{root.name}",))
            except claims.ClaimBlocked as exc:
                return str(exc)
            return "won"

        with ThreadPoolExecutor(2) as workers:
            assert sorted(workers.map(start, roots)) == ["slot_busy", "won"]
    assert git(remote, "rev-list", "--count", claims.REF) == "3"
    assert "story-" not in git(remote, "show", claims.REF + ":claims.json")
    assert not git(roots[0], "status", "--porcelain")


def test_other_slots_accounts_and_aliases(copies):
    _, (a, b) = copies
    claims.reserve(a, "football", "1425", ("first", "same-copy"))
    with pytest.raises(claims.ClaimBlocked, match="already_reserved"):
        claims.reserve(a, "football", "1425", ("first", "same-copy"))
    with pytest.raises(claims.ClaimBlocked, match="slot_busy"):
        claims.reserve(b, "football", "1425", ("second",))
    with pytest.raises(claims.ClaimBlocked, match="duplicate"):
        claims.reserve(b, "football", "1510", ("relay", "same-copy"))
    claims.reserve(b, "football", "1510", ("second",))
    claims.reserve(b, "hockey", "1425", ("first",))


def test_missing_remote_blocks_payment(tmp_path):
    git(tmp_path, "init", "-q")
    with pytest.raises(claims.ClaimBlocked, match="unavailable"):
        claims.reserve(tmp_path, "football", "1425", ("first",))


def test_two_clones_only_one_create_task(copies, monkeypatch):
    from newsagent import flux
    from newsagent.runtime import write_json

    _, roots = copies
    attempts = []
    uploads = []
    monkeypatch.setattr(flux, "_key", lambda: "stub")
    monkeypatch.setattr(flux, "upload_image", lambda path: uploads.append(path) or "local")
    monkeypatch.setattr(flux, "_create_task", lambda *a, **kw: attempts.append(1) or "task")
    monkeypatch.setattr(flux, "_wait", lambda *a, **kw: "mock")
    monkeypatch.setattr(flux, "_save_card", lambda url, dest, size: dest.write_bytes(b"ok"))
    monkeypatch.setattr(flux, "reserve_job", lambda log: claims.reserve(
        log.local.parents[3], "football", log.slot.stem, log.keys))
    barrier = Barrier(2)

    def render(root):
        run = root / "memory/runs/story"
        write_json(run / "story.json", {"url": "https://t.me/demo/1"})
        write_json(run / "slot-plan.json", {"publish_at": "2026-12-25T14:25:00+03:00"})
        source = run / "photo.jpg"
        source.write_bytes(b"original")
        token = flux._approved.set(True)
        try:
            barrier.wait(timeout=5)
            flux.render_card(source, None, "prompt", run / "designed.jpg")
            return "paid"
        except claims.ClaimBlocked as exc:
            return str(exc)
        finally:
            flux._approved.reset(token)

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(render, roots)) == ["already_reserved", "paid"]
    assert len(attempts) == len(uploads) == 1


def test_read_only_ledger_and_profile_separation(copies):
    remote, (a, b) = copies
    assert claims.check_ledger(b, "football", "") == {"ledger": "missing"}
    claims.reserve(a, "football", "20261225-1425", ("story",))
    assert claims.check_ledger(b, "football", "20261225-1425")["reserved"]
    assert not claims.check_ledger(b, "hockey", "20261225-1425")["reserved"]
    assert git(remote, "rev-list", "--count", claims.REF) == "1"


def test_split_push_and_fetch_cannot_both_pay(copies, tmp_path):
    _, (a, b) = copies
    wrong = tmp_path / "wrong.git"
    git(tmp_path, "init", "-q", "--bare", str(wrong))
    git(a, "remote", "set-url", "--push", "origin", str(wrong))
    with pytest.raises(claims.ClaimBlocked, match="unavailable"):
        claims.reserve(a, "football", "1425", ("story",))
    claims.reserve(b, "football", "1425", ("story",))


def test_lost_push_acknowledgement_uses_existing_commit(copies, monkeypatch):
    remote, (a, b) = copies
    actual = claims._git

    def git_with_lost_reply(root, command, *args, **kwargs):
        result = actual(root, command, *args, **kwargs)
        if command == "push":
            raise subprocess.TimeoutExpired("git", 20)
        return result

    monkeypatch.setattr(claims, "_git", git_with_lost_reply)
    claims.reserve(a, "football", "1425", ("story",))
    with pytest.raises(claims.ClaimBlocked, match="already_reserved"):
        claims.reserve(b, "football", "1425", ("story",))
    assert git(remote, "rev-list", "--count", claims.REF) == "1"
