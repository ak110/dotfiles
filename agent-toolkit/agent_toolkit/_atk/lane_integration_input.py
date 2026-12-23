from __future__ import annotations

import contextlib
import datetime
import math
import pathlib
import time
import typing

from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._common import display_time
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import locations, path_kinds, related_wis


def unsaved_plans(record: dict[str, typing.Any]) -> list[pathlib.Path]:
    """レーンの割当のWIを扱い、作業先に残っている計画を返す。読めない計画は数えない。  pyfltr: allow-comment"""
    assigned = set(_lane_records.allocation(record)["lane_wis"])
    found = []
    for directory in locations.PLAN_DIRECTORIES:
        for path in sorted(locations.working_lists_root(None, directory).rglob("*.md")):
            with contextlib.suppress(OSError, ValueError):
                if path_kinds.is_plan_main_file(str(path)) and assigned & related_wis.plan_related_wis(
                    path.read_text(encoding="utf-8"), path
                ):
                    found.append(path)
    return found


def lane_started_at(value: object) -> datetime.datetime:
    try:
        started = datetime.datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        started = None
    if started is None or started.tzinfo is None:
        raise ValueError(Check.MISTAKE.explain(f"lane_started_atは時差付きISO 8601で指定する: {value}"))
    return started


def check_lane_started_before_now(started: datetime.datetime) -> datetime.datetime:
    now = datetime.datetime.now().astimezone()
    if started > now:
        raise ValueError(
            Check.MISTAKE.explain(
                f"lane_started_atが現在時刻より後にある: "
                f"受け取った値={display_time.format_display_time(started, seconds=True)}, "
                f"現在時刻={display_time.format_display_time(now, seconds=True)}。"
                "最初のレーン担当の起動時刻を時差付きISO 8601（例: 2026-10-19T09:00:00+09:00）で指定し直して再実行する"
            )
        )
    return now


def finalization_values(state: dict[str, typing.Any], started: datetime.datetime) -> dict[str, str]:
    completed = check_lane_started_before_now(started)
    seconds = math.floor((completed - started).total_seconds())
    target = pathlib.Path(state["input"]["target"])
    return {
        "integrated_head_short": _lane_records.git(target, "rev-parse", "--short=7", state["integrated_head"]),
        "completed_at": completed.isoformat(timespec="seconds"),
        "lane_seconds": str(seconds),
    }


def _worktree_status(tree: pathlib.Path) -> tuple[bool, list[str]]:
    status = _lane_records.git(tree, "status", "--porcelain=v2", "-z", "--untracked-files=all", "--ignore-submodules=none")
    entries = iter(status.split("\0"))
    tracked = False
    untracked: list[str] = []
    for entry in entries:
        if not entry or entry.startswith("# "):
            continue
        if entry.startswith("? "):
            untracked.append(entry[2:])
            continue
        if entry.startswith("2 "):
            # 改名・複製の行は、直後のNUL区切りの要素に元のパスを持つ。  pyfltr: allow-comment
            next(entries, None)
        if not entry.startswith("1 .M SC.. "):
            tracked = True
    return tracked, untracked


def has_worktree_changes(tree: pathlib.Path) -> bool:
    tracked, untracked = _worktree_status(tree)
    return tracked or bool(untracked)


def default_target_worktree(repo: pathlib.Path, branch: str) -> pathlib.Path:
    repo = repo.resolve()
    registered = _lane_records.worktrees(repo)
    if registered.get(str(repo)) == branch:
        return repo
    targets = sorted(path for path, checked_out in registered.items() if checked_out == branch)
    if len(targets) == 1:
        return pathlib.Path(targets[0])
    if targets:
        raise ValueError(
            Check.DATA.explain(
                f"統合先branch {branch} をcheckoutするworktreeが複数ある: {targets}。--target-worktree <絶対パス>で指定する"
            )
        )
    raise ValueError(
        Check.DATA.explain(
            f"統合先branch {branch} をcheckoutするworktreeがない。"
            f"git worktree listで確認し、{branch}をcheckoutした後に--target-worktree <絶対パス>で指定する"
        )
    )


_PACKED_REFS_WAIT_SECONDS = 2.0
_PACKED_REFS_POLL_SECONDS = 0.05


def _wait_for_shared_lock(lock: pathlib.Path) -> None:
    started = time.monotonic()
    while True:
        try:
            updated = lock.stat().st_mtime
        except FileNotFoundError:
            return
        elapsed = time.monotonic() - started
        remaining = _PACKED_REFS_WAIT_SECONDS - elapsed
        if remaining <= 0:
            age = max(0.0, time.time() - updated)
            raise ValueError(
                Check.DATA.explain(
                    f"共有Gitロックが残っている: {lock}（待機 {elapsed:.2f}秒、更新から {age:.2f}秒）。"
                    "gitプロセスの稼働を確かめ、動いていないと確認できた場合だけロックを手動で除いて再実行する"
                )
            )
        time.sleep(min(_PACKED_REFS_POLL_SECONDS, remaining))


def assert_integration_tree(
    record: dict[str, typing.Any], target: pathlib.Path, branch: str, *, target_state: bool = True
) -> pathlib.Path:
    """レーンと統合先の登録と、作業ツリー・中断状態を確かめる。

    `target_state`をFalseにすると統合先の作業ツリーと中断状態を確かめない。
    統合先は他レーンの短い更新が統合先単位の排他の中で一時的にロックファイルを作るため、
    その排他の外（統合の開始時）では登録だけを確かめ、作業ツリーと中断状態は排他の中で確かめる。
    レーン側は検証を実行する場所なので未追跡ファイルも拒否する。
    統合先の未追跡ファイルは、差分を進める直前に`assert_target_untracked_clear`で差分のパスと照合する。
    pyfltr: allow-comment
    """
    worktree = pathlib.Path(record["worktree"])
    if not record.get("ready") or _lane_records.common(target) != record["common_dir"]:
        raise ValueError(Check.DATA.explain("準備状態または統合先のGit共通ディレクトリが所有記録と異なる"))
    for tree, expected in ((worktree, record["branch"]), (target, branch)):
        registered = _lane_records.worktrees(tree)
        actual = registered.get(str(tree))
        if tree == target and actual != expected:
            candidates = sorted(path for path, checked_out in registered.items() if checked_out == expected)
            suggestion = f"--target-worktree {candidates[0]}" if len(candidates) == 1 else "--target-worktree <絶対パス>"
            raise ValueError(
                Check.DATA.explain(
                    f"worktreeとbranchの登録が所有記録と異なる: {tree}（期待: {expected}、現在: {actual or 'なし'}、"
                    f"候補: {candidates}）。{suggestion}を指定する"
                )
            )
        if actual != expected or _lane_records.common(tree) != record["common_dir"]:
            raise ValueError(Check.DATA.explain(f"worktreeとbranchの登録が所有記録と異なる: {tree}"))
        if tree == target and not target_state:
            continue
        assert_quiescent_tree(tree, expected, untracked=tree != target)
    for name in ("packed-refs.lock", "reftable/tables.list.lock"):
        _wait_for_shared_lock(pathlib.Path(record["common_dir"]) / name)
    return worktree


def assert_quiescent_tree(tree: pathlib.Path, branch: str, *, untracked: bool = True) -> None:
    tracked, untracked_paths = _worktree_status(tree)
    if tracked or (untracked and untracked_paths):
        raise ValueError(Check.DATA.explain(f"統合作業ツリーに未commitまたは未追跡の変更がある: {tree}"))
    for name in (*_lane_records.GIT_OPERATIONS, "index.lock", "HEAD.lock"):
        if pathlib.Path(_lane_records.git(tree, "rev-parse", "--path-format=absolute", "--git-path", name)).exists():
            raise ValueError(Check.DATA.explain(f"Gitの中断状態がある: {tree}: {name}"))
    # reftable形式ではrefs/headsがファイルなので、`--git-path`へ渡すとGitが失敗する。  # pyfltr: allow-comment
    branch_lock = f"refs/heads/{branch}.lock"
    if (pathlib.Path(_lane_records.common(tree)) / branch_lock).exists():
        raise ValueError(Check.DATA.explain(f"Gitの中断状態がある: {tree}: {branch_lock}"))


def _paths_conflict(untracked: str, changed: str) -> bool:
    # 入れ子のリポジトリと登録済みworktreeは末尾`/`付きのディレクトリ1件で返る。  pyfltr: allow-comment
    untracked = untracked.rstrip("/")
    return untracked == changed or changed.startswith(f"{untracked}/") or untracked.startswith(f"{changed}/")


def assert_target_untracked_clear(target: pathlib.Path, new_head: str) -> None:
    """統合先の`HEAD`から`new_head`までの差分のパスと衝突する未追跡ファイルを拒否する。

    衝突は同じパス、差分のパスの祖先（未追跡の`a`と差分の`a/b`）、子孫（未追跡の`a/b`と差分のファイル`a`）とする。
    統合先へ行う操作はfast-forwardだけなので、衝突しない未追跡ファイルは統合の結果を変えない。
    `--force`でも外さない。未追跡ファイルは変更しない。
    pyfltr: allow-comment
    """
    _tracked, untracked = _worktree_status(target)
    if not untracked:
        return
    diff = _lane_records.git(target, "diff", "--name-only", "-z", "--no-renames", "HEAD", new_head)
    changed = [path for path in diff.split("\0") if path]
    conflicts = sorted({path for path in untracked if any(_paths_conflict(path, other) for other in changed)})
    if conflicts:
        raise ValueError(
            Check.DATA.explain(
                f"統合先の作業ツリーに、統合の差分のパスと衝突する未追跡ファイルがある: {target}: {conflicts}。"
                "統合先を変えずに止めた。担当外のファイルは削除せず統合先の外へ移して退避し、同じlane integrateを再実行する"
            )
        )
