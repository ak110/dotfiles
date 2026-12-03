from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import typing
from collections.abc import Generator

lazy import psutil
lazy import yaml

from agent_toolkit._atk import lane_prepare_outputs, managed_temp, run_command
from agent_toolkit._common import atomic_file, delegated_session, file_lock, state_paths
from agent_toolkit._git import command as git_command
from agent_toolkit._git import worktree_exclude
from agent_toolkit._git import worktrees as git_worktrees
from agent_toolkit._plan import selection

SESSION_ENV = "AGENT_TOOLKIT_LANE_SESSION_ID"

ID = re.compile(r"[A-Za-z0-9_-]+\Z")

LANE = selection.LANE_ID

# 固定作成先と担当名に使う表示番号。割当の識別子とは寿命が異なり、回収後に別の割当へ回る。  # pyfltr: allow-comment
LANE_SLOT = re.compile(r"lane-[0-9]{2}\Z")

TIMEOUT = 120


def record_errors() -> tuple[type[BaseException], ...]:
    return (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
        psutil.Error,
        managed_temp.ManagedTempError,
    )


def current_session_id() -> str | None:
    for name in (SESSION_ENV, *delegated_session.CURRENT_CONVERSATION_ENVS):
        value = os.environ.get(name)
        if value and ID.fullmatch(value):
            return value
    return None


def session_directory(session_id: str) -> pathlib.Path:
    if not ID.fullmatch(session_id):
        raise ValueError("セッション識別子は英数字・ハイフン・アンダースコアで指定する")
    return state_paths.state_dir() / "lanes" / session_id


@contextlib.contextmanager
def locked(session_id: str) -> Generator[pathlib.Path]:
    directory = session_directory(session_id)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "operation.lock").open("a+", encoding="utf-8") as stream:
        file_lock.acquire_lock(stream)
        try:
            yield directory
        finally:
            file_lock.release_lock(stream)


@contextlib.contextmanager
def lane_locked(record_path: pathlib.Path, *, blocking: bool = True) -> Generator[None]:
    """同じレーンの所有登録を変える操作（統合・作成・回収）を互いに排他する。

    統合はrebase・検証・最終化の間この排他だけを保持し、所有session共通の`locked`を持ち続けない。
    他のレーンの統合と短い区間の操作を待たせないためである。
    取得順はレーン単位、統合先単位、所有session単位、作成先の番号の順に固定し、逆順の取得を作らない。 pyfltr: allow-comment
    """
    record_path.parent.mkdir(parents=True, exist_ok=True)
    with record_path.with_suffix(".lock").open("a+", encoding="utf-8") as stream:
        try:
            file_lock.acquire_lock(stream, blocking=blocking)
        except OSError as error:
            if blocking:
                raise
            raise ValueError(f"{record_path.stem}の統合が実行中。統合の終了後に同じ操作を再実行する") from error
        try:
            yield
        finally:
            file_lock.release_lock(stream)


def target_locked(record: dict[str, typing.Any], branch: str) -> contextlib.AbstractContextManager[None]:
    return _keyed_locked(f"{record['common_dir']}\0{branch}")


def placement_locked(common_dir: str, scope: str | None) -> contextlib.AbstractContextManager[None]:
    return _keyed_locked(f"{common_dir}\0placement:{scope or ''}")


@contextlib.contextmanager
def _keyed_locked(name: str) -> Generator[None]:
    key = hashlib.sha256(name.encode()).hexdigest()[:32]
    directory = state_paths.state_dir() / "lane-targets"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{key}.lock").open("a+", encoding="utf-8") as stream:
        file_lock.acquire_lock(stream)
        try:
            yield
        finally:
            file_lock.release_lock(stream)


def save(path: pathlib.Path, record: dict[str, typing.Any]) -> None:
    atomic_file.atomic_write(path, json.dumps(record, ensure_ascii=False) + "\n")


def git(repo: pathlib.Path, *argv: str) -> str:
    result = git_command.run(list(argv), repo, capture_output=True, text=True, check=False, timeout=TIMEOUT)
    if result.returncode:
        raise ValueError(f"git {argv[0]}が終了{result.returncode}: {result.stderr.strip()}")
    return result.stdout.strip()


def common(repo: pathlib.Path) -> str:
    return git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")


def branches(repo: pathlib.Path) -> list[str]:
    return [
        ref.removeprefix("refs/heads/") for ref in git(repo, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines()
    ]


def worktrees(repo: pathlib.Path) -> dict[str, str]:
    return {str(entry.path.resolve()): entry.branch or "" for entry in git_worktrees.list_worktrees(repo, timeout=TIMEOUT)}


@dataclasses.dataclass(frozen=True)
class ResourceState:
    worktree_path: bool
    worktree_registered: bool
    branch: bool

    @property
    def absent(self) -> bool:
        return not (self.worktree_path or self.worktree_registered or self.branch)


def validate_repository(record: dict[str, typing.Any], repo: pathlib.Path) -> None:
    if common(repo) != record["common_dir"]:
        raise ValueError("repoのGit共通ディレクトリが所有記録と異なる")


def path_absent(path: pathlib.Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def cleanup_repository(record: dict[str, typing.Any]) -> pathlib.Path:
    repo = pathlib.Path(record["repo"])
    if path_absent(repo):
        anchor = pathlib.Path(record["common_dir"])
        try:
            validate_repository(record, anchor)
            candidates = git_worktrees.list_worktrees(anchor, timeout=TIMEOUT, strict_locations=True)
            worktree = pathlib.Path(record["worktree"])
            for candidate in sorted(candidates, key=lambda item: item.path == worktree):
                if candidate.bare or not candidate.path.is_dir():
                    continue
                lookup = candidate.path.resolve()
                if (
                    common(lookup) == record["common_dir"]
                    and pathlib.Path(git(lookup, "rev-parse", "--show-toplevel")) == lookup
                ):
                    return lookup
        except (OSError, ValueError) as error:
            raise ValueError(f"統合先 {repo} がなく、同じリポジトリを照会できない: {error}") from error
        raise ValueError(f"統合先 {repo} がなく、同じリポジトリを照会できる作業ツリーがない")
    validate_repository(record, repo)
    return repo


def resource_state(record: dict[str, typing.Any], *, lookup: pathlib.Path | None = None) -> ResourceState:
    origin = pathlib.Path(record["repo"])
    repo = origin if lookup is None else lookup
    validate_repository(record, repo)
    worktree = pathlib.Path(record["worktree"])
    if repo == origin:
        registered = str(worktree) in worktrees(repo)
        exists = os.path.lexists(worktree)
    else:
        trees = git_worktrees.list_worktrees(repo, timeout=TIMEOUT, strict_locations=True)
        registered = any(entry.path.resolve() == worktree for entry in trees)
        exists = not path_absent(worktree)
    return ResourceState(exists, registered, record["branch"] in branches(repo))


def branch_is_integrated(record: dict[str, typing.Any], repo: pathlib.Path) -> bool:
    integration = record.get("integration")
    if isinstance(integration, dict) and integration.get("phase") == "finalized":
        new_head = integration.get("new_head")
        if isinstance(new_head, str) and git(repo, "rev-parse", f"refs/heads/{record['branch']}") == new_head:
            return True
    result = git_command.run(
        ["merge-base", "--is-ancestor", f"refs/heads/{record['branch']}", f"refs/heads/{record['base_branch']}"],
        repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=TIMEOUT,
    )
    if result.returncode == 1:
        raise ValueError("レーンbranchに統合先branchへ含まれないcommitがある。成果を統合してから同じlane deleteを再実行する")
    if result.returncode:
        raise ValueError(f"git merge-baseが終了{result.returncode}: {result.stderr.strip()}")
    return True


def main_worktree(repo: pathlib.Path) -> pathlib.Path:
    main = git_worktrees.list_worktrees(repo, timeout=TIMEOUT)[0]
    if main.bare:
        raise ValueError("repoが主作業ツリーを持たない。--worktreeで作成先を指定する")
    return main.path.resolve()


def exclude_placement(main: pathlib.Path) -> None:
    try:
        worktree_exclude.ensure_excluded(main)
    except worktree_exclude.ExcludeError as error:
        raise ValueError(f"固定作成先の除外を設定できない（{error}）。`git status`と`info/exclude`を確認する") from error


def resource_name(lane: str, scope: str | None = None) -> str:
    return f"process-wi-{lane}" if scope is None else f"process-wi-{scope}-{lane}"


def display_lane(record: dict[str, typing.Any]) -> str:
    # 番号を記録しない以前の登録は、割当の識別子が番号を兼ねる。  # pyfltr: allow-comment
    return record.get("display_lane") or record["lane"]


def fixed_worktree(repo: pathlib.Path, lane: str, scope: str | None = None) -> pathlib.Path:

    return main_worktree(repo).joinpath(*worktree_exclude.WORKTREE_PARENT.parts, resource_name(lane, scope))


def read_selection(record: dict[str, typing.Any]) -> dict[str, typing.Any] | None:
    try:
        text = pathlib.Path(record["selection_file"]).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    current = selection_snapshot(yaml.safe_load(text), record["lane"])
    held = record.get("selection", {})
    if (
        current.get("unlisted")
        and isinstance(held, dict)
        and held.get("unlisted")
        and held.get("integrated")
        and (record.get("integration") or {}).get("phase") == "finalized"
    ):
        current["integrated"] = True
    return current


def selection_lane_bound(path: pathlib.Path) -> int:
    restore = (
        "選定原本からレーン上限を取得できない。元の原本は残し、"
        "現形式で候補数だけが欠落・不正なら、`atk run-script pick-wi-check -- <選定原本> --repair-lane-bound "
        "--work-dir <対象worktree> --output <別の保存先>`で修復する。"
        "修復先を`atk run-script pick-wi-check -- <修復先> --work-dir <対象worktree>`で検査し、終了0の時だけ使う。"
        "別の欄に不良がある場合や旧形式は元の選定原本を復元する"
    )
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, yaml.YAMLError) as exc:
        raise ValueError(restore) from exc
    limit = selection.active_lane_bound(document)
    if limit is None:
        raise ValueError(restore)
    return limit


def selection_snapshot(document: object, lane: str) -> dict[str, typing.Any]:
    decisions = selection.decisions(document)
    costs = selection.lane_costs(document)
    items = [
        row for row in decisions or [] if isinstance(row, dict) and selection.lane_owns(row, lane) and selection.WI_KEY in row
    ]
    completed_lanes = selection.integrated_lanes(document)
    processed = sorted(str(row[selection.WI_KEY]) for row in items if selection.wi_is_integrated(row, completed_lanes))
    snapshot: dict[str, typing.Any] = {
        "lane_wis": sorted(str(row[selection.WI_KEY]) for row in items),
        "processed_wis": processed,
        "integrated": len(processed) == len(items) and (bool(items) or lane in completed_lanes),
    }
    if (
        decisions is not None
        and costs is not None
        and all(
            isinstance(row, dict)
            and selection.WI_KEY in row
            and isinstance(row.get(selection.LANE_KEY), str)
            and row[selection.LANE_KEY] != lane
            for row in decisions
        )
        and all(
            isinstance(row, dict) and isinstance(row.get(selection.LANE_KEY), str) and row[selection.LANE_KEY] != lane
            for row in costs
        )
    ):
        snapshot["unlisted"] = True
    return snapshot


def selection_state(record: dict[str, typing.Any]) -> dict[str, typing.Any]:
    current = read_selection(record)
    if current is not None:
        record["selection"] = current
        return current
    held = record.get("selection")
    if not isinstance(held, dict):
        raise ValueError(
            f"選定原本{record['selection_file']}が失効し、所有登録に選定情報が無い。"
            "成果のbranchを保持して作成先を解放するには"
            f"`atk lane recover --session-id {record['session_id']} --lane {record['lane']}`を実行する"
        )
    return held


def require_selection(record: dict[str, typing.Any]) -> None:
    current = read_selection(record)
    if current is None:
        raise ValueError(f"選定YAMLが存在しない: {record['selection_file']}。選定結果の出力先を指定する")
    record["selection"] = current


def recovered(record: dict[str, typing.Any]) -> bool:
    recovery = record.get("recovery")
    return isinstance(recovery, dict) and recovery.get("phase") == "done"


def integration_directory(record: dict[str, typing.Any]) -> pathlib.Path:
    return pathlib.Path(record["record_path"]).with_name(f"{record['lane']}-integration")


def persist_observed(record: dict[str, typing.Any], key: str, observed: dict[str, typing.Any]) -> dict[str, typing.Any]:
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", key) + "-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    directory = integration_directory(record) / name
    directory.mkdir(parents=True, exist_ok=True)
    persisted = dict(observed)
    persisted.pop("argv", None)
    for field in ("record_path", "stdout_path", "stderr_path"):
        source = observed.get(field)
        if isinstance(source, str) and pathlib.Path(source).is_file():
            destination = directory / pathlib.Path(source).parent.name / pathlib.Path(source).name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if pathlib.Path(source).resolve() != destination.resolve():
                shutil.copyfile(source, destination)
            persisted[field] = str(destination)
    if isinstance(persisted.get("record_path"), str):
        atomic_file.atomic_write(pathlib.Path(persisted["record_path"]), json.dumps(persisted, ensure_ascii=False) + "\n")
    return command_receipt(persisted)


def integration_receipt(state: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {
        key: state[key] for key in ("phase", "old_head", "new_head", "integrated_head", "finalization_values") if key in state
    } | {"results": {key: command_receipt(value) for key, value in state.get("results", {}).items() if isinstance(value, dict)}}


def command_receipt(observed: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {
        key: observed[key]
        for key in (
            "record_path",
            "stdout_path",
            "stderr_path",
            "child_exit_code",
            "wrapper_exit_code",
            "timed_out",
            "signal",
            "failure",
            "reused_from",
        )
        if key in observed
    }


def commands(path: pathlib.Path | None) -> dict[str, list[str]]:
    if path is None:
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) - {"create", "prepare", "delete", "prepare_outputs"}:
        raise ValueError("手順ファイルはcreate・prepare・deleteのargvと任意のprepare_outputsを持つJSON objectで指定する")
    for key, argv in value.items():
        if key == "prepare_outputs":
            if not isinstance(argv, list) or not all(isinstance(path, str) for path in argv):
                raise ValueError("prepare_outputsはworktree相対パスの文字列配列で指定する")
            for raw in argv:
                lane_prepare_outputs.relative_path(raw)
            continue
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            raise ValueError("各手順は空でない文字列のargv配列で指定する")
    return value


def procedure(record: dict[str, typing.Any], phase: str) -> None:
    argv = record["commands"].get(phase)
    if argv is None:
        return
    fields = {name: record[name] for name in ("repo", "worktree", "branch", "lane")}
    expanded = []
    for argument in argv:
        for name, value in fields.items():
            argument = argument.replace("{" + name + "}", value)
        expanded.append(argument)
    observed, code, failure = run_command.execute(
        expanded, pathlib.Path(record["repo"]), record["procedure_timeout"], capture_inputs=False
    )
    record.setdefault("procedure_results", {})[phase] = command_receipt(observed)
    save(pathlib.Path(record["record_path"]), record)
    if code:
        raise ValueError(f"{phase}手順が終了{code}: {failure or observed['record_path']}。手順を直して同じ操作を再実行する")


def hook_diagnostics(record: dict[str, typing.Any], event: str) -> pathlib.Path:
    """操作ごとの診断を期限付き領域へ置き、既存所有記録へ最新の所在を残す。"""
    directory = managed_temp.create_managed_temp("worktree-hook")
    record.setdefault("hook_diagnostics", {})[event] = str(directory)
    save(pathlib.Path(record["record_path"]), record)
    return directory


def positive_timeout(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("上限秒数は有限の正の値で指定する")
    return seconds


def record_summary(record: dict[str, typing.Any]) -> dict[str, typing.Any]:
    if not isinstance(outputs := record.get("prepare_outputs"), dict):
        return record
    # 依存ツリーの全ファイルをCLIへ出さず、詳細はrecord_pathの原本に残す。  # pyfltr: allow-comment
    entries = outputs.get("entries")
    summary = {"roots": outputs.get("roots", []), "entry_count": len(entries) if isinstance(entries, dict) else 0}
    return {**record, "prepare_outputs": summary}


def list_resources(session_id: str | None = None) -> dict[str, typing.Any]:
    root = state_paths.state_dir() / "lanes"
    directories = [session_directory(session_id)] if session_id else sorted(root.iterdir()) if root.exists() else []
    records: list[dict[str, typing.Any]] = []
    results: list[dict[str, typing.Any]] = []
    errors: list[dict[str, typing.Any]] = []
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    raise ValueError("登録または回収結果はJSON objectである必要がある")
                if path.name == "cleanup-result.json" and "result_path" in value:
                    observed_path = pathlib.Path(value["result_path"])
                    if not observed_path.is_absolute():
                        raise ValueError("回収結果の保存先は絶対パスである必要がある")
                    if not observed_path.is_file():
                        results.append({"record_path": str(path), "record": value, "expired": True})
                        continue
                    value = json.loads(observed_path.read_text(encoding="utf-8"))
                target = results if path.name == "cleanup-result.json" else records
                target.append({"record_path": str(path), "record": record_summary(value) if target is records else value})
            except (OSError, UnicodeError, ValueError) as error:
                errors.append({"record_path": str(path), "reason": str(error)})
    return {"records": records, "results": results, "errors": errors}
