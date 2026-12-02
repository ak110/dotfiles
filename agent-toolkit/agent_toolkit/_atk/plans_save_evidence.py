from __future__ import annotations

import hashlib
import json
import pathlib
import re
import subprocess
from typing import Literal

from agent_toolkit._atk import plans_bundle, plans_storage
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._git import command as git
from agent_toolkit._plan import bundle_kinds, locations

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")

ENV = "AGENT_TOOLKIT_PLAN_SAVE_EVIDENCE"
SaveState = Literal["synced", "local", "absent", "different", "unknown"]


def _fingerprints(contents: dict[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}


def record(
    evidence: pathlib.Path,
    notes: pathlib.Path,
    directory: locations.PlanDirectory,
    relative: pathlib.Path,
    bundle: tuple[pathlib.Path, ...],
    working_bundle: tuple[pathlib.Path, ...],
) -> dict[str, object]:
    entry: dict[str, object] = {
        "notes": str(notes.resolve()),
        "directory": directory,
        "relative": relative.as_posix(),
        "files": _fingerprints(plans_storage.bundle_contents(bundle)),
        "working_files": _fingerprints(plans_storage.bundle_contents(working_bundle)),
    }
    atomic_write(evidence, json.dumps(entry, ensure_ascii=False) + "\n", fsync=True)
    return entry


def record_commit(evidence: pathlib.Path, entry: dict[str, object], notes: pathlib.Path) -> None:
    entry["commit"] = git.output(["rev-parse", "--verify", "HEAD"], notes)
    atomic_write(evidence, json.dumps(entry, ensure_ascii=False) + "\n", fsync=True)


def _remote_tip(notes: pathlib.Path) -> str:
    branch = git.output(["symbolic-ref", "HEAD"], notes)
    remote, ref = git.output(["for-each-ref", "--format=%(upstream:remotename) %(upstream:remoteref)", branch], notes).split()
    if remote == "." or not ref.startswith("refs/heads/"):
        raise ValueError("公開先branchを確定できない")
    oid, found_ref = git.run(
        ["ls-remote", "--exit-code", "--refs", remote, ref], notes, check=True, capture_output=True, text=True, timeout=15
    ).stdout.split()
    if found_ref != ref or not _OID.fullmatch(oid):
        raise ValueError("照会したbranchを確認できない")
    return oid


def _working_fingerprints(source: pathlib.Path) -> dict[str, str]:
    names = {source.name, *(kind.name_for(source.stem) for kind in bundle_kinds.STORED_ATTACHMENTS)}
    paths = tuple(path for path in source.parent.iterdir() if path.name in names and path.is_file() and not path.is_symlink())
    return _fingerprints(plans_storage.bundle_contents(paths))


def status(evidence: pathlib.Path, source: pathlib.Path) -> tuple[SaveState, str]:
    location = str(evidence)
    try:
        data = json.loads(evidence.read_text(encoding="utf-8"))
        notes = pathlib.Path(data["notes"])
        directory = data["directory"]
        relative = pathlib.Path(data["relative"])
        expected = data["files"]
        commit = data.get("commit")
        if (
            directory not in locations.PLAN_DIRECTORIES
            or not notes.is_absolute()
            or relative.is_absolute()
            or len(relative.parts) != 3
            or ".." in relative.parts
            or relative.name != source.name
            or not isinstance(expected, dict)
            or source.name not in expected
            or (commit is not None and (not isinstance(commit, str) or not _OID.fullmatch(commit)))
        ):
            raise ValueError("保存証拠と計画が対応しない")
        location = str(notes / directory / relative)
        if (
            commit
            and _fingerprints(
                plans_bundle.bundle_contents_at_ref(notes, relative, commit, directory=directory, include_orphans=True)
            )
            != expected
        ):
            return "different", location
        local = _fingerprints(
            plans_bundle.bundle_contents_at_ref(notes, relative, "HEAD", directory=directory, include_orphans=True)
        )
        remote = _fingerprints(
            plans_bundle.bundle_contents_at_ref(notes, relative, _remote_tip(notes), directory=directory, include_orphans=True)
        )
        if (local and local != expected) or (remote and remote != expected):
            return "different", location
        if remote == expected:
            return "synced", location
        if local == expected:
            return "local", location
        if not local and not remote and not commit:
            working = data["working_files"]
            if not source.is_file() or not working:
                return "unknown", f"{location}（再保存する元の作業ファイルを確認できない）"
            if _working_fingerprints(source) != working:
                return "different", f"{location}（元の作業ファイルが試行時と異なる）"
            return "absent", location
        return "unknown", location
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as error:
        return "unknown", f"{location}（{type(error).__name__}: {error}）"
