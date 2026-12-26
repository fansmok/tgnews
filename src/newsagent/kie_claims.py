"""Атомарная бронь Kie между чистыми VM Cursor через существующий Git origin."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
from pathlib import Path

from newsagent.runtime import profile_id, repo_root

REF = "refs/heads/tgnews-kie-claims"


class ClaimBlocked(RuntimeError):
    """Чужую минуту нельзя ни оплачивать, ни занимать постом с оригиналом."""


def _git(root: Path, *args: str, data: str = "") -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "tgnews"
        env[f"GIT_{role}_EMAIL"] = "tgnews@localhost"
    result = subprocess.run(
        ["git", *args], cwd=root, env=env, input=data, text=True, capture_output=True, timeout=20, check=True,
    )
    return result.stdout.strip()


def _head(root: Path) -> str:
    line = _git(root, "ls-remote", "--refs", "origin", REF)
    if not line:
        return ""
    sha, name = line.split()
    if name != REF or not re.fullmatch("[a-f0-9]{40,64}", sha):
        raise ValueError
    return sha


def _claims(root: Path, parent: str) -> list[str]:
    _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "origin", parent)
    claims = json.loads(_git(root, "show", parent + ":claims.json"))
    if not isinstance(claims, list) or not all(
        isinstance(key, str) and re.fullmatch("[a-f0-9]{64}", key) for key in claims
    ):
        raise ValueError
    return claims


def _digest(profile: str, key: str) -> str:
    return hashlib.sha256(f"{profile}/{key}".encode()).hexdigest()


def check_ledger(root: Path, profile: str, minute: str) -> dict:
    """Только чтение. Наличие брони не доказывает, что Kie списал кредиты."""
    try:
        parent = _head(root)
        if not parent:
            return {"ledger": "missing"}
        claims = _claims(root, parent)
        result = {"ledger": "readable"}
        if minute:
            result.update(slot_msk=minute, reserved=_digest(profile, "slot/" + minute) in claims)
        return result
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return {"ledger": "unavailable"}


def reserve(root: Path, profile: str, minute: str, keys: tuple[str, ...]) -> None:
    """Один fast-forward сразу для минуты, ссылки и точной перепечатки. Без checkout и force."""
    slot = _digest(profile, "slot/" + minute)
    stories = [_digest(profile, "story/" + key) for key in keys]
    try:
        parent = _head(root)
        for _ in range(4):
            claims = _claims(root, parent) if parent else []
            if slot in claims:
                if stories and all(key in claims for key in stories):
                    raise ClaimBlocked("already_reserved")
                raise ClaimBlocked("slot_busy")
            if any(key in claims for key in stories):
                raise ClaimBlocked("duplicate")
            # Файл содержит только отпечатки. У каждого участника своя версия коммита,
            # иначе Git может вернуть «уже отправлено» сразу двум одинаковым процессам.
            payload = json.dumps([*claims, slot, *stories], indent=1)
            blob = _git(root, "hash-object", "-w", "--stdin", data=payload)
            tree = _git(root, "mktree", data=f"100644 blob {blob}\tclaims.json\n")
            parents = ["-p", parent] if parent else []
            commit = _git(root, "commit-tree", tree, *parents, "-m", "reserve " + secrets.token_hex(16))
            try:
                _git(root, "push", "origin", f"{commit}:{REF}")
                # Push URL может отличаться от fetch URL. Нельзя тратить деньги,
                # пока другие VM не видят результат в общем журнале.
                observed = _head(root)
                if observed == commit:
                    return
                if observed:
                    _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "origin", observed)
                    _git(root, "merge-base", "--is-ancestor", commit, observed)
                    return
                break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                current = _head(root)
                if current == commit:
                    return
                if not current or current == parent:
                    break
                parent = current
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        pass
    raise ClaimBlocked("kie_reservation_unavailable")


def reserve_job(log) -> None:
    if not log.slot or not log.keys:
        raise ClaimBlocked("kie_missing_identity")
    reserve(repo_root(), profile_id(), log.slot.stem, log.keys)
