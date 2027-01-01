from __future__ import annotations

import json
import pathlib
import shlex
import time
import uuid

from agent_toolkit._atk import trial_git
from agent_toolkit._atk.managed_temp import trial_registry as registry
from agent_toolkit._common import atomic_file, display_time
from agent_toolkit._common.rejection import Check

_ARCHIVE_DAYS = 30


def _archive_place(
    file: pathlib.Path, record: registry.Record, detached: tuple[str, ...]
) -> tuple[pathlib.Path, str, int, dict[str, str]]:
    ref = trial_git.ARCHIVE_PREFIX + record.trial.id
    expires = int(time.time()) + _ARCHIVE_DAYS * 86400
    saved_location = {
        "ref": ref,
        "expires": display_time.format_display_time(expires),
        "restore": (
            f"atk trial-worktree create <managed-temp内の未作成のパス> --repo {shlex.quote(str(record.common))} --base {ref}"
        ),
    }
    if detached:
        saved_location["commits"] = " ".join(detached)
    return file.parent.parent / "trial-archives" / file.name, ref, expires, saved_location


def _parents(oids: tuple[str, ...]) -> list[str]:
    return [argument for oid in oids for argument in ("-p", oid)]


def missing(record: registry.Record, detached: tuple[str, ...]) -> list[str]:
    existing = trial_git.ref_oid(record.common, trial_git.ARCHIVE_PREFIX + record.trial.id)
    return [
        oid
        for oid in detached
        if existing is None
        or trial_git.git(record.common, "merge-base", "--is-ancestor", oid, existing, allowed=(0, 1)).returncode
    ]


def saved(file: pathlib.Path, record: registry.Record, detached: tuple[str, ...] = ()) -> dict[str, str] | None:
    manifest, ref, _expires, location = _archive_place(file, record, detached)
    if not registry.exists(manifest) or trial_git.ref_oid(record.common, ref) is None:
        return None
    expires = json.loads(manifest.read_text(encoding="utf-8"))["expires"]
    return {**location, "expires": display_time.format_display_time(expires)}


def archive_tip(file: pathlib.Path, record: registry.Record, tip: str, detached: tuple[str, ...]) -> dict[str, str]:
    manifest, ref, expires, saved_location = _archive_place(file, record, detached)
    existing = trial_git.ref_oid(record.common, ref)
    if existing not in (None, tip):
        # ディレクトリがある間に作った控えは、試行の先端を親に持ち、未コミットの差分も含む。 pyfltr: allow-comment(判断の理由)
        if missing(record, (tip, *detached)):
            raise trial_git.Retained(Check.DATA.explain("既存の控えが試行と一致しない"))
        tip = existing
    elif detached:
        parents = _parents((tip, *detached))
        message = "Trial " + record.trial.id
        tip = registry.oid(trial_git.line(record.common, "commit-tree", tip + "^{tree}", *parents, "-m", message))
    atomic_file.atomic_write(manifest, json.dumps({"common": str(record.common), "oid": tip, "expires": expires}), fsync=True)
    if existing is None:
        trial_git.git(record.common, "update-ref", "--no-deref", ref, tip, "0" * len(tip))
    return saved_location


def archive(file: pathlib.Path, record: registry.Record, head: str, detached: tuple[str, ...]) -> dict[str, str]:
    trial = record.trial
    path = trial.path
    manifest, ref, expires, saved_location = _archive_place(file, record, detached)
    index = trial_git.admin_directory(record) / ("atk-index-" + uuid.uuid4().hex)
    try:
        staged = registry.oid(trial_git.line(path, "write-tree"))
        trial_git.git(path, "read-tree", staged, index=index)
        trial_git.git(path, "add", "-A", index=index)
        tree = registry.oid(trial_git.git(path, "write-tree", index=index).stdout.decode().strip())
    finally:
        index.unlink(missing_ok=True)
    existing = trial_git.ref_oid(path, ref)
    if existing:
        saved = json.loads(manifest.read_text(encoding="utf-8")) if registry.regular(manifest) else {}
        if (
            saved.get("oid") != existing
            or saved.get("staged") != staged
            or trial_git.line(path, "rev-parse", existing + "^{tree}") != tree
            or trial_git.line(path, "rev-parse", existing + "^") != head
            or missing(record, detached)
        ):
            raise trial_git.Retained(Check.DATA.explain("既存の控えが試行と一致しない"))
        saved["expires"] = expires
        atomic_file.atomic_write(manifest, json.dumps(saved), fsync=True)
        return saved_location
    parents = ["-p", head]
    if staged not in (tree, trial_git.line(path, "rev-parse", head + "^{tree}")):
        parents.extend(["-p", registry.oid(trial_git.line(path, "commit-tree", staged, "-p", head, "-m", "Trial index"))])
    parents.extend(_parents(detached))
    oid = registry.oid(trial_git.line(path, "commit-tree", tree, *parents, "-m", "Trial " + trial.id))
    data = {"common": str(record.common), "oid": oid, "staged": staged, "expires": expires}
    atomic_file.atomic_write(manifest, json.dumps(data), fsync=True)
    trial_git.git(path, "update-ref", "--no-deref", ref, oid, "0" * len(oid))
    return saved_location


def expire(state: pathlib.Path) -> None:
    for file in (state / ".sweep" / "trial-archives").glob("*.json"):
        try:
            if not registry.ID.fullmatch(file.stem) or not registry.regular(file):
                continue
            if registry.exists(registry.record_file(state, file.stem)):
                continue
            data = json.loads(file.read_text(encoding="utf-8"))
            if time.time() < data["expires"]:
                continue
            common = pathlib.Path(data["common"])
            if common.is_absolute() and not registry.exists(common):
                file.unlink()
                continue
            if not common.is_absolute() or trial_git.common(common) != common:
                continue
            ref = trial_git.ARCHIVE_PREFIX + file.stem
            if trial_git.ref_oid(common, ref) is not None:
                trial_git.git(common, "update-ref", "--no-deref", "-d", ref, registry.oid(data["oid"]))
            file.unlink()
        except trial_git.RECOVERY_ERRORS:
            continue
