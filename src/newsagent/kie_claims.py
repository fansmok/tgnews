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


def reserve(root: Path, profile: str, minute: str, keys: tuple[str, ...]) -> None:
    """Один fast-forward сразу для минуты, ссылки и точной перепечатки. Без checkout и force."""
    def digest(key: str) -> str:
        return hashlib.sha256(f"{profile}/{key}".encode()).hexdigest()

    slot = digest("slot/" + minute)
    stories = [digest("story/" + key) for key in keys]
    try:
        parent = _head(root)
        for _ in range(4):
            claims = []
            if parent:
                _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "origin", parent)
                claims = json.loads(_git(root, "show", parent + ":claims.json"))
                if not isinstance(claims, list) or not all(
                    isinstance(key, str) and re.fullmatch("[a-f0-9]{64}", key) for key in claims
                ):
                    raise ValueError
            if slot in claims:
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
                return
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
