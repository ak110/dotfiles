from __future__ import annotations

import datetime
import math
import pathlib
import time
import typing

from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._common import display_time
from agent_toolkit._common.rejection import Check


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
                f"統合先ブランチ {branch} をチェックアウトするworktreeが複数ある: {targets}。取り込みに使う1つだけを残す"
            )
        )
    raise ValueError(
        Check.DATA.explain(
            f"統合先ブランチ {branch} をチェックアウトするworktreeがない。"
            f"リポジトリ（{repo}）で{branch}をチェックアウトしてから再実行する"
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
                    "gitプロセスの稼働を確かめ、動いていないと確認できた場合だけロックを自分で除いて再実行する"
                )
            )
        time.sleep(min(_PACKED_REFS_POLL_SECONDS, remaining))


def assert_lane_tree(record: dict[str, typing.Any]) -> pathlib.Path:
    worktree = pathlib.Path(record["worktree"])
    if not record.get("ready"):
        raise ValueError(Check.DATA.explain("レーンの準備が終わっていない。`atk lane create`を同じ引数で再実行する"))
    branch = record["branch"]
    if _lane_records.common(worktree) != record["common_dir"] or (
        _lane_records.worktrees(worktree).get(str(worktree)) != branch
    ):
        raise ValueError(Check.DATA.explain(f"worktreeとブランチの登録が所有記録と異なる: {worktree}"))
    assert_quiescent_tree(worktree, branch)
    return worktree


def assert_target_tree(record: dict[str, typing.Any], target: pathlib.Path, branch: str, *, target_state: bool = True) -> None:
    if _lane_records.common(target) != record["common_dir"]:
        raise ValueError(Check.DATA.explain("統合先のGit共通ディレクトリが所有記録と異なる"))
    registered = _lane_records.worktrees(target)
    if (actual := registered.get(str(target))) != branch:
        candidates = sorted(path for path, checked_out in registered.items() if checked_out == branch)
        raise ValueError(
            Check.DATA.explain(
                f"worktreeとブランチの登録が所有記録と異なる: {target}（期待: {branch}、現在: {actual or 'なし'}、"
                f"候補: {candidates}）"
            )
        )
    if target_state:
        assert_quiescent_tree(target, branch, untracked=False)
    for name in ("packed-refs.lock", "reftable/tables.list.lock"):
        _wait_for_shared_lock(pathlib.Path(record["common_dir"]) / name)


def assert_quiescent_tree(tree: pathlib.Path, branch: str, *, untracked: bool = True) -> None:
    tracked, untracked_paths = _worktree_status(tree)
    if tracked or (untracked and untracked_paths):
        raise ValueError(Check.DATA.explain(f"取り込み作業ツリーに未コミットまたは未追跡の変更がある: {tree}"))
    for name in (*_lane_records.GIT_OPERATIONS, "index.lock", "HEAD.lock"):
        if pathlib.Path(_lane_records.git(tree, "rev-parse", "--path-format=absolute", "--git-path", name)).exists():
            raise ValueError(Check.DATA.explain(f"Gitの中断状態がある: {tree}: {name}"))
    # reftable形式ではrefs/headsがファイルなので、`--git-path`へ渡すとGitが失敗する。 pyfltr: allow-comment(外部制約)
    branch_lock = f"refs/heads/{branch}.lock"
    if (pathlib.Path(_lane_records.common(tree)) / branch_lock).exists():
        raise ValueError(Check.DATA.explain(f"Gitの中断状態がある: {tree}: {branch_lock}"))


def _paths_conflict(untracked: str, changed: str) -> bool:
    untracked = untracked.rstrip("/")
    return untracked == changed or changed.startswith(f"{untracked}/") or untracked.startswith(f"{changed}/")


def assert_target_untracked_clear(target: pathlib.Path, new_head: str) -> None:
    _tracked, untracked = _worktree_status(target)
    if not untracked:
        return
    diff = _lane_records.git(target, "diff", "--name-only", "-z", "--no-renames", "HEAD", new_head)
    changed = [path for path in diff.split("\0") if path]
    conflicts = sorted({path for path in untracked if any(_paths_conflict(path, other) for other in changed)})
    if conflicts:
        raise ValueError(
            Check.DATA.explain(
                f"統合先の作業ツリーに、取り込みの差分のパスと衝突する未追跡ファイルがある: {target}: {conflicts}。"
                "統合先を変えずに止めた。担当外のファイルは削除せず統合先の外へ移して退避し、同じ`atk lane submit`を再実行する"
            )
        )
