from __future__ import annotations

import datetime
import functools
import json
import re
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path

from agent_toolkit._git import command
from effect_candidate_classification import Release

_COMMIT = re.compile(r"[0-9a-fA-F]{7,64}\Z")
_MARKETPLACE = ".claude-plugin/marketplace.json"

HISTORY_ERRORS = (OSError, ValueError, subprocess.CalledProcessError)


def history_diagnostic(path: Path, error: OSError | ValueError | subprocess.CalledProcessError) -> str:
    detail: str | bytes | None = error.stderr if isinstance(error, subprocess.CalledProcessError) else None
    if isinstance(detail, bytes):
        detail = detail.decode(errors="replace")
    message = next((line.strip() for line in (detail or str(error)).splitlines() if line.strip()), type(error).__name__)
    return f"宛先のGit履歴を読めない: {path}（{message}）"


def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    result = command.run(args, cwd=repo, input=data, capture_output=True, check=True)
    return result.stdout


class History:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.includes = functools.lru_cache(maxsize=8192)(self._includes)
        self._revisions: dict[str, str | None] = {}
        self.files: dict[str, tuple[str, ...]] = {}
        self._release_bits: dict[str, int] = {}
        self._supplied: dict[str, int] = {}

    def prepare_ancestry(self, releases: Iterable[Release]) -> None:
        targets = tuple(dict.fromkeys(value.commit for value in releases))
        wanted = {value for value in self._revisions.values() if value is not None}
        if not targets or not wanted:
            return
        self._release_bits = {target: 1 << i for i, target in enumerate(targets)}
        request = "".join(target + "\n" for target in targets).encode()
        output = _git(self.path, "rev-list", "--topo-order", "--parents", "--stdin", data=request)
        reached = self._release_bits.copy()
        for line in output.decode().splitlines():
            commit, *parents = line.split()
            bits = reached.pop(commit, 0)
            if commit in wanted:
                self._supplied[commit] = bits
            for parent in parents:
                reached[parent] = reached.get(parent, 0) | bits

    def prepare(self, revisions: Iterable[str]) -> None:
        values = tuple(dict.fromkeys(value for value in revisions if _COMMIT.fullmatch(value)))
        if not values:
            return
        queries = "".join(value + "^{commit}\n" for value in values).encode()
        lines = _git(self.path, "cat-file", "--batch-check=%(objectname) %(objecttype)", data=queries).splitlines()
        for revision, line in zip(values, lines, strict=True):
            oid, _, object_type = line.decode().partition(" ")
            self._revisions[revision] = oid if object_type == "commit" else None
        commits = {value for value in self._revisions.values() if value is not None}
        if not commits:
            return
        request = "".join(value + "\n" for value in sorted(commits)).encode()
        raw = _git(
            self.path,
            "diff-tree",
            "--stdin",
            "--root",
            "-r",
            "--name-only",
            "--diff-merges=first-parent",
            "--always",
            "--format=%x00%H",
            "-z",
            data=request,
        )
        parts = iter(raw.split(b"\0"))
        current = None
        current_files: list[str] = []
        for field in parts:
            if not field:
                if current is not None:
                    self.files[current] = tuple(current_files)
                current = next(parts, b"").decode() or None
                current_files = []
            elif current is not None:
                path = field.removeprefix(b"\n") if not current_files else field
                current_files.append(path.decode(errors="surrogateescape"))

    def _includes(self, commit: str, tree: str) -> bool:
        if not (_COMMIT.fullmatch(commit) and _COMMIT.fullmatch(tree)):
            return False
        if (bits := self._release_bits.get(tree)) is not None and commit in self.files:
            return bool(bits & self._supplied.get(commit, 0))
        result = command.run(["merge-base", "--is-ancestor", commit, tree], cwd=self.path, capture_output=True, check=False)
        if result.returncode not in (0, 1):
            raise subprocess.CalledProcessError(result.returncode, result.args, stderr=result.stderr)
        return result.returncode == 0

    def resolve(self, value: str) -> str | None:
        if value in self._revisions:
            return self._revisions[value]
        if not _COMMIT.fullmatch(value):
            return None
        try:
            return _git(self.path, "rev-parse", "--verify", "--end-of-options", value + "^{commit}").decode().strip()
        except subprocess.CalledProcessError:
            return None

    def development_commits(self, counts: Iterable[int], ref: str = "refs/remotes/origin/develop") -> dict[int, str]:
        """開発バージョンの第4成分（`git rev-list --count`の祖先数）を、refの履歴で一意に定まるcommitへ解決する。

        マージを含む履歴では同じ祖先数のcommitが複数ありうるため、一意でない数は解決しない。
        祖先の集合を親から子へ一度だけ積み上げ、子を全て処理した親の集合は手放してメモリを抑える。pyfltr: allow-comment
        """
        wanted = set(counts)
        if not wanted:
            return {}
        try:
            output = _git(self.path, "rev-list", "--topo-order", "--reverse", "--parents", ref)
        except subprocess.CalledProcessError:
            return {}
        rows = [line.split() for line in output.decode().splitlines()]
        pending_children: dict[str, int] = {}
        for _, *parents in rows:
            for parent in parents:
                pending_children[parent] = pending_children.get(parent, 0) + 1
        ancestors: dict[str, int] = {}
        found: dict[int, list[str]] = {}
        for index, (commit, *parents) in enumerate(rows):
            bits = 1 << index
            for parent in parents:
                bits |= ancestors.get(parent, 0)
                pending_children[parent] -= 1
                if pending_children[parent] == 0:
                    ancestors.pop(parent, None)
            if (count := bits.bit_count()) in wanted:
                found.setdefault(count, []).append(commit)
            if pending_children.get(commit, 0):
                ancestors[commit] = bits
        return {count: commits[0] for count, commits in found.items() if len(commits) == 1}

    def tags(self) -> tuple[Release, ...]:
        rows = (
            _git(
                self.path,
                "for-each-ref",
                "--sort=creatordate",
                "--format=%(refname:short)%09%(creatordate:iso-strict)%09%(*objectname)%09%(objectname)",
                "refs/tags/v*",
            )
            .decode()
            .splitlines()
        )
        return tuple(
            Release(version[1:], peeled or object_id, datetime.datetime.fromisoformat(moment))
            for version, moment, peeled, object_id in (row.split("\t") for row in rows)
            if version.startswith("v") and moment
        )

    def marketplace(self) -> dict[str, tuple[Release, ...]]:
        rows = (
            _git(
                self.path,
                "log",
                "--first-parent",
                "--reverse",
                "--format=%H%x09%cI",
                "refs/remotes/origin/HEAD",
                "--",
                _MARKETPLACE,
            )
            .decode()
            .splitlines()
        )
        boundaries = [row.split("\t", 1) for row in rows]
        objects = _blob_batch(self.path, (f"{commit}:{_MARKETPLACE}" for commit, _ in boundaries))
        seen: dict[str, dict[str, Release]] = {}
        for (commit, moment), blob in zip(boundaries, objects, strict=True):
            if blob is None:
                continue
            data = json.loads(blob)
            for entry in data.get("plugins", ()):
                name, version = entry.get("name"), entry.get("version")
                if isinstance(name, str) and isinstance(version, str):
                    seen.setdefault(name, {}).setdefault(
                        version, Release(version, commit, datetime.datetime.fromisoformat(moment))
                    )
        return {name: tuple(versions.values()) for name, versions in seen.items()}


def _blob_batch(repo: Path, objects: Iterable[str]) -> Iterator[bytes | None]:
    queries = "".join(value + "\n" for value in objects).encode()
    output = _git(repo, "cat-file", "--batch", data=queries)
    start = 0
    while start < len(output):
        end = output.index(b"\n", start)
        header = output[start:end].split()
        start = end + 1
        if header[-1] == b"missing":
            yield None
            continue
        if len(header) != 3 or header[1] != b"blob":
            raise ValueError("公開履歴のmarketplaceがファイルでない")
        size = int(header[2])
        yield output[start : start + size]
        start += size + 1
