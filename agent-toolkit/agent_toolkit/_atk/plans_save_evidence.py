from __future__ import annotations

import hashlib
import json
import pathlib
import re
import subprocess
from collections.abc import Callable
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._atk import git_sync, plans_bundle, plans_checkout, plans_storage
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git
from agent_toolkit._plan import bundle_kinds, locations, owner_records

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")

ENV = "AGENT_TOOLKIT_PLAN_SAVE_EVIDENCE"
DEFER_CLEANUP_ENV = "AGENT_TOOLKIT_PLAN_SAVE_DEFER_CLEANUP"
SaveState = Literal["synced", "local", "absent", "different", "unknown"]


def _working_blob_oid(notes: pathlib.Path, path: pathlib.Path, git_path: pathlib.Path) -> str:
    return git.output(["hash-object", "--path", git_path.as_posix(), "--", str(path)], notes)


def _saved_bundle_problem(
    notes: pathlib.Path, directory: locations.PlanDirectory, relative: pathlib.Path, expected: dict[pathlib.Path, str]
) -> str | None:
    present = plans_bundle.saved_plan_bundle(notes, relative, directory=directory)
    if {item.name for item in expected} != {item.name for item in present}:
        return "保存先の計画と付属記録の構成がローカルcommitと一致しない"
    current = git.run(
        ["--literal-pathspecs", "diff", "--quiet", "--no-ext-diff", "HEAD", "--", *(item.as_posix() for item in expected)],
        notes,
        capture_output=True,
    )
    if current.returncode != 0 or any(_working_blob_oid(notes, notes / item, item) != oid for item, oid in expected.items()):
        return "指定ファイルの内容がprivate-notesのローカルcommitと一致しない（計画本体と付属記録を照合）"
    return None


def explicit_saved_problem(path: pathlib.Path) -> str | None:
    notes = locations.private_notes_root()
    try:
        directory, relative, saved = locations.locate_plan_input(path, private_notes=notes, saved_only=True)
        if directory is None or not saved or path.is_symlink():
            return "private-notesの正規の保存先の原本ではない"
        try:
            locations.validate_plan_relative_path(relative.as_posix())
        except ValueError:
            locations.validate_migrated_plan_relative_path(relative.as_posix())
        git_path = (pathlib.Path(directory) / relative).as_posix()
        saved_object = git.run(["cat-file", "-t", f"HEAD:{git_path}"], notes, check=False, capture_output=True)
        if saved_object.returncode != 0 or saved_object.stdout.strip() != b"blob":
            return "private-notesのローカルcommitに保存されていない"
        expected = plans_bundle.bundle_entries_at_ref(notes, relative, "HEAD", directory=directory)
        return _saved_bundle_problem(notes, directory, relative, expected)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"private-notesの正規の保存先とローカルcommitを照合できない: {error}"


def _fingerprints(contents: dict[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}


class Cleanup(TypedDict):
    working_main: str
    checked_out: bool
    metadata: dict[str, str]


class SaveEvidence(TypedDict):
    notes: str
    directory: locations.PlanDirectory
    relative: str
    files: dict[str, str]
    working_files: dict[str, str]
    cleanup: NotRequired[Cleanup]
    commit: NotRequired[str]


def record(
    evidence: pathlib.Path,
    notes: pathlib.Path,
    directory: locations.PlanDirectory,
    relative: pathlib.Path,
    bundle: tuple[pathlib.Path, ...],
    working_bundle: tuple[pathlib.Path, ...],
    *,
    working_main: pathlib.Path | None = None,
    checked_out: bool = False,
) -> SaveEvidence:
    entry: SaveEvidence = {
        "notes": str(notes.resolve()),
        "directory": directory,
        "relative": relative.as_posix(),
        "files": {
            path.name: _working_blob_oid(notes, path, pathlib.Path(directory) / relative.with_name(path.name))
            for path in bundle
            if path.is_file() and not path.is_symlink()
        },
        "working_files": _fingerprints(plans_storage.bundle_contents(working_bundle)),
    }
    if working_main is not None:
        metadata = _working_metadata(working_main)
        entry["cleanup"] = {
            "working_main": str(working_main),
            "checked_out": checked_out,
            "metadata": _fingerprints(plans_storage.bundle_contents(tuple(path for path in metadata if path.is_file()))),
        }
    atomic_write(evidence, json.dumps(entry, ensure_ascii=False) + "\n", fsync=True)
    return entry


def record_commit(evidence: pathlib.Path, entry: SaveEvidence, notes: pathlib.Path) -> None:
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


def _working_paths(source: pathlib.Path) -> tuple[pathlib.Path, ...]:
    paths = (source, *(source.with_name(kind.name_for(source.stem)) for kind in bundle_kinds.STORED_ATTACHMENTS))
    return tuple(path for path in paths if path.exists() or path.is_symlink())


def _working_metadata(source: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    return owner_records.owner_record_path(source), source.with_name(bundle_kinds.CREATED_RECORD.name_for(source.stem))


class _WorkingPlanChanged(ValueError):
    def __init__(self, reason: str, names: set[str]) -> None:
        super().__init__(f"{reason}: {', '.join(sorted(names))}")


def _snapshots_match(
    paths: tuple[pathlib.Path, ...], expected: dict[str, str], *, editable: bool = False
) -> dict[pathlib.Path, tuple[tuple[int, int], bytes]]:
    if any(path.is_symlink() or not path.is_file() for path in paths):
        raise ValueError(Check.DATA.explain("作業側に通常ファイルでない計画または付属記録がある"))
    snapshots = plans_storage.working_snapshots(paths)
    changed = {
        path.name for path, (_, content) in snapshots.items() if hashlib.sha256(content).hexdigest() != expected.get(path.name)
    }
    if changed:
        if editable:
            raise _WorkingPlanChanged(Check.DATA.explain("残っている作業ファイルが保存時と異なる"), changed)
        raise ValueError(Check.DATA.explain(f"残っている作業ファイルが保存時と異なる: {', '.join(sorted(changed))}"))
    return snapshots


def _finish_cleanup(
    data: SaveEvidence,
    source: pathlib.Path,
    notes: pathlib.Path,
    directory: locations.PlanDirectory,
    relative: pathlib.Path,
    before_cleanup: Callable[[pathlib.Path], None] | None,
    *,
    check_only: bool,
) -> None:
    cleanup = data.get("cleanup")
    if cleanup is None:
        _, _, saved_source = locations.locate_plan_input(source, private_notes=notes)
        if not saved_source and _working_paths(source):
            raise ValueError(Check.DATA.explain("残っている作業ファイルの回収先を確定できない"))
        return
    main = pathlib.Path(cleanup["working_main"])
    if check_only and source != main:
        raise ValueError(Check.DATA.explain("保存証拠と指定した作業先が対応しない"))
    found_directory, requested, saved_source = locations.locate_plan_input(main, private_notes=notes)
    working_root = locations.working_lists_root(None, directory)
    if found_directory != directory or saved_source or requested not in (pathlib.Path(relative.name), relative):
        raise ValueError(Check.DATA.explain("保存証拠と作業先が対応しない"))
    with git_sync.repo_lock(notes):
        saved = pathlib.Path(directory) / relative
        paths = _working_paths(main)
        if check_only and main in paths and (changed := {path.name for path in paths} ^ data["working_files"].keys()):
            raise _WorkingPlanChanged(Check.DATA.explain("作業側の計画と付属記録の構成が保存時と異なる"), changed)
        snapshots = _snapshots_match(paths, data["working_files"], editable=True)
        metadata = tuple(path for path in _working_metadata(main) if path.exists() or path.is_symlink())
        metadata_snapshots = _snapshots_match(metadata, cleanup["metadata"])
        if cleanup["checked_out"]:
            checkout = plans_checkout.read_checkout_record(requested, directory=directory)
            if checkout is not None and checkout[0] != relative:
                raise ValueError(Check.DATA.explain("保存証拠と取得元が対応しない"))
        if check_only or before_cleanup is not None:
            if _bundle_at(notes, directory, relative, "HEAD") != data["files"]:
                raise ValueError(Check.DATA.explain("参照更新の前に保存版が変わった"))
            expected_saved = {saved.with_name(name): oid for name, oid in data["files"].items()}
            if problem := _saved_bundle_problem(notes, directory, relative, expected_saved):
                raise ValueError(Check.DATA.explain(f"保存先の作業ツリーが確認済みの保存版と異なる: {problem}"))
        if check_only:
            return
        if before_cleanup is not None:
            before_cleanup(notes / saved)
        if paths and cleanup["checked_out"]:
            plans_storage.remove_checked_out_working_bundle(paths, snapshots, relative)
        elif paths:
            destinations = tuple(notes / saved.with_name(path.name) for path in paths)
            plans_storage.remove_finalized_working_bundle(paths, snapshots, destinations, relative, working_root)
        if metadata:
            plans_storage.remove_working_files(metadata, metadata_snapshots, relative)
        if cleanup["checked_out"]:
            plans_checkout.remove_checkout_record(requested, directory=directory)
        if main.parent.is_relative_to(working_root) and main.parent != working_root:
            plans_storage.remove_empty_working_directories(main.parent, working_root)


def _bundle_at(notes: pathlib.Path, directory: locations.PlanDirectory, relative: pathlib.Path, ref: str) -> dict[str, str]:
    return {
        path.name: oid for path, oid in plans_bundle.bundle_entries_at_ref(notes, relative, ref, directory=directory).items()
    }


def status(
    evidence: pathlib.Path,
    source: pathlib.Path,
    *,
    finish_cleanup: bool = False,
    check_cleanup: bool = False,
    local_only: bool = False,
    before_cleanup: Callable[[pathlib.Path], None] | None = None,
) -> tuple[SaveState, str]:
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
            raise ValueError(Check.DATA.explain("保存証拠と計画が対応しない"))
        location = str(notes / directory / relative)
        if commit and _bundle_at(notes, directory, relative, commit) != expected:
            return "different", location
        local = _bundle_at(notes, directory, relative, "HEAD")
        remote = {} if local_only else _bundle_at(notes, directory, relative, _remote_tip(notes))
        if (local and local != expected) or (remote and remote != expected):
            return "different", location
        if remote == expected or (local_only and local == expected):
            if finish_cleanup or check_cleanup:
                try:
                    _finish_cleanup(data, source, notes, directory, relative, before_cleanup, check_only=check_cleanup)
                except _WorkingPlanChanged as error:
                    checkout = plans_checkout.read_checkout_record(relative, directory=directory)
                    if checkout is None:
                        action = (
                            "残る作業側の計画本体と付属記録を別の場所へ退避し、"
                            "atk wi-processing-lists checkout <保存先の絶対パス>で原本を取得する。"
                            "退避した内容と照合し、採用する差分だけを取得先に反映する。"
                        )
                    elif checkout[0] == relative and source == locations.working_lists_root(None, directory) / relative.name:
                        action = "この計画は取得済み。その取得先の本体と付属記録を保存時の原本と照合し、採用する差分を残す。"
                    else:
                        return "different", f"{location}（{error}）。取得記録の保存元・作業先と対象計画の対応を確認する"
                    return "different", (
                        f"{location}（{error}）。{action}"
                        "atk wi-processing-lists commit <取得した計画本体の絶対パス>で保存する。"
                        "変更を照合後、manifestの該当する計画に commands: [] と saved: <保存先の絶対パス> を指定し、"
                        "同じ統合の --check-only を再実行する"
                    )
                except ValueError as error:
                    return "different", f"{location}（{error}）"
            return ("local" if local_only else "synced"), location
        if local == expected:
            return "local", location
        if not local and not remote and not commit:
            working = data["working_files"]
            if not source.is_file() or not working:
                return "unknown", f"{location}（再保存する元の作業ファイルを確認できない）"
            paths = _working_paths(source)
            if any(path.is_symlink() or not path.is_file() for path in paths) or (
                _fingerprints(plans_storage.bundle_contents(paths)) != working
            ):
                return "different", f"{location}（元の作業ファイルが試行時と異なる）"
            return "absent", location
        return "unknown", location
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        git_sync.GitSyncError,
        git_sync.RepoLockTimeoutError,
        KeyError,
        TypeError,
    ) as error:
        return "unknown", f"{location}（{type(error).__name__}: {error}）"
