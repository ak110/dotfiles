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
from collections.abc import Generator, Mapping

lazy import psutil
lazy import yaml

from agent_toolkit._atk import config_repositories, config_settings, lane_prepare_outputs, managed_temp, run_command
from agent_toolkit._atk import place as _place
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._common import atomic_file, delegated_session, file_lock, private_notes, state_paths, unused_locks
from agent_toolkit._common.rejection import Check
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

GIT_OPERATIONS = ("rebase-apply", "rebase-merge", "BISECT_START", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")
"""作業ツリーのgitdirにあればGit操作の中断を表す目印。回収・統合・孤立資源の判定が同じ一覧を使う。  pyfltr: allow-comment"""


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


def hook_session() -> str:
    """WorktreeCreate・WorktreeRemove hookへ渡す会話ID。会話の外から呼ばれたときは固定の名前を渡す。  pyfltr: allow-comment"""
    return current_session_id() or "atk-lane"


def caller_sessions(explicit: str | None = None) -> frozenset[str]:
    """操作する会話として、割当のWIのリースと照合する会話IDの集合を返す。  pyfltr: allow-comment"""
    found = {*_lease.holder_sessions(os.environ), *(value for value in (explicit, current_session_id()) if value)}
    return frozenset(found)


def lanes_root(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return (state_paths.state_dir() if state_root is None else state_root) / "lanes"


def record_directory(common_dir: str, base_branch: str) -> pathlib.Path:
    """リポジトリ・統合先ごとの登録の置き場所。持ち主の会話に依らず、同じ割当は同じパスになる。  pyfltr: allow-comment"""
    return lanes_root() / hashlib.sha256(f"{common_dir}\0{base_branch}".encode()).hexdigest()[:16]


def find_records(lane: str, common_dir: str | None = None, base_branch: str | None = None) -> list[pathlib.Path]:
    """割当識別子の登録をすべての置き場所から探す。会話IDの置き場所に残る以前の登録も同じに扱う。  pyfltr: allow-comment"""
    root = lanes_root()
    found = []
    for directory in sorted(root.iterdir()) if root.is_dir() else []:
        path = directory / f"{lane}.json"
        if not path.is_file():
            continue
        if common_dir is not None:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except OSError, UnicodeError, ValueError:
                continue
            if not isinstance(value, dict) or value.get("common_dir") != common_dir:
                continue
            if base_branch is not None and value.get("base_branch") != base_branch:
                continue
        found.append(path)
    return found


def find_lane(lane: str, repo: pathlib.Path | None) -> pathlib.Path:
    """呼び出し元が指した1つの割当の登録を返す。一意に決まらなければ何も選ばずに候補を示す。

    repoは統合先worktreeで、そのGit共通ディレクトリとcheckout中のbranchで限定する。 pyfltr: allow-comment
    """
    if not LANE.fullmatch(lane):
        raise ValueError(Check.MISTAKE.explain("レーンは割当識別子（lane-NNかlane-<先頭WIのID>）で指定する"))
    if repo is None:
        found = find_records(lane)
    else:
        found = find_records(lane, common(repo), git(repo, "symbolic-ref", "--short", "HEAD"))
    if len(found) == 1:
        return found[0]
    if not found:
        raise ValueError(
            Check.MISTAKE.explain(f"割当{lane}の登録が無い。`atk lane delete --list`で割当識別子と統合先を確認する")
        )
    candidates = []
    for path in found:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            candidates.append(f"{path}（repo {value.get('repo')}、統合先 {value.get('base_branch')}）")
        except OSError, UnicodeError, ValueError, AttributeError:
            candidates.append(f"{path}（読めない）")
    raise ValueError(
        Check.DATA.explain(
            f"割当{lane}の登録が{len(found)}件あり、対象を1つに決められないため何もしない: {'、'.join(candidates)}。"
            "統合先worktreeの絶対パスを`--repo`に加えて1件に限定する"
            "（同じ統合先に複数ある時は`--record <登録の絶対パス>`で指す）"
        )
    )


def registered_path(path: pathlib.Path) -> pathlib.Path:
    """呼び出し元が絶対パスで指した登録を、登録の置き場所にある割当の登録に限って返す。  pyfltr: allow-comment"""
    resolved = path.resolve()
    if not (resolved.parent.parent == lanes_root().resolve() and LANE.fullmatch(resolved.stem) and resolved.suffix == ".json"):
        raise ValueError(Check.MISTAKE.explain(f"--recordには`atk lane delete --list`のrecord_pathを指定する: {path}"))
    if not resolved.is_file():
        raise ValueError(Check.MISTAKE.explain(f"指定した登録が無い: {path}"))
    return resolved


def record_path(common_dir: str, base_branch: str, lane: str) -> pathlib.Path:
    found = find_records(lane, common_dir, base_branch)
    if len(found) > 1:
        raise ValueError(
            Check.DATA.explain(
                f"同じ割当{lane}の登録が複数ある: {', '.join(map(str, found))}。"
                f"`atk lane delete --lane {lane}`で使い終えた登録を回収してから再実行する"
            )
        )
    return found[0] if found else record_directory(common_dir, base_branch) / f"{lane}.json"


class LaneLock:
    def __init__(self) -> None:
        self.retired = False

    def retire(self) -> None:
        """回収した登録のロックを、解放のときに消す。待つ側は取得後に同じ実体かを確かめて取り直す。  pyfltr: allow-comment"""
        self.retired = True


def _same_file(stream: typing.IO[str], path: pathlib.Path) -> bool:
    try:
        return os.path.samestat(os.fstat(stream.fileno()), path.stat())
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def lane_locked(record_path: pathlib.Path, *, blocking: bool = True) -> Generator[LaneLock]:
    """同じ割当の登録を変える操作（統合・作成・回収）を互いに排他する。

    統合はrebase・検証・最終化の間この排他を保持する。取得順はレーン単位、統合先単位、作成先の番号の順に固定する。
    回収した登録のロックは消すため、取得後にパスと開いたファイルが同じ実体かを確かめ、違えば取り直す。 pyfltr: allow-comment
    """
    lock_path = record_path.with_suffix(".lock")
    while True:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            stream = lock_path.open("a+", encoding="utf-8")
        except FileNotFoundError:
            continue
        handle = LaneLock()
        with stream:
            try:
                file_lock.acquire_lock(stream, blocking=blocking)
            except OSError as error:
                if blocking:
                    raise
                raise ValueError(
                    Check.OWNER.explain(f"{record_path.stem}の統合が実行中。統合の終了後に同じ操作を再実行する")
                ) from error
            try:
                if not _same_file(stream, lock_path):
                    continue
                yield handle
                if handle.retired and os.name != "nt":
                    lock_path.unlink(missing_ok=True)
            finally:
                file_lock.release_lock(stream)
        if handle.retired:
            if os.name == "nt":
                # Windowsは保持中に消せない。解放後に他が開いていれば消せずに残り、sweepが片付ける。  pyfltr: allow-comment
                with contextlib.suppress(OSError):
                    lock_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                lock_path.parent.rmdir()
        return


def retire_record(path: pathlib.Path, lock: LaneLock, *, receipt: pathlib.Path | None = None) -> None:
    """登録を外し、ロックと空になった置き場所も解放時に消す。  pyfltr: allow-comment"""
    if receipt is None:
        path.unlink(missing_ok=True)
    else:
        path.replace(receipt)
    ci_fix_marker(path).unlink(missing_ok=True)
    lock.retire()


def ci_fix_marker(record_path: pathlib.Path) -> pathlib.Path:
    """CI修正担当を起動したレーンの印。統合時検証が共有の実行枠を優先で取る。

    統合は登録を読み込んだまま保存し直すため、登録の外のファイルに置いて統合中の起動でも失わない。  pyfltr: allow-comment
    """
    return record_path.with_suffix(".ci-fix")


def mark_ci_fix(worktree: pathlib.Path) -> pathlib.Path | None:
    resolved = worktree.resolve()
    root = lanes_root()
    for record in sorted(root.glob("*/*.json")) if root.is_dir() else []:
        try:
            value = json.loads(record.read_text(encoding="utf-8"))
        except OSError, UnicodeError, ValueError:
            continue
        if isinstance(value, dict) and value.get("worktree") and pathlib.Path(value["worktree"]).resolve() == resolved:
            atomic_file.atomic_write(ci_fix_marker(record), "")
            return record
    return None


def sweep(state_root: pathlib.Path | None = None) -> None:
    """登録のないロック・CI修正の印・旧形式の回収結果の索引・空の置き場所を消す。使用中のロックは残す。

    回収の後とagents_serverの定期の片付けが呼ぶ。期限を待たないのは、
    登録のないロックと索引が判定に使われないためである。 pyfltr: allow-comment
    """
    root = lanes_root(state_root)
    for directory in sorted(root.iterdir()) if root.is_dir() else []:
        if not directory.is_dir() or directory.is_symlink():
            continue
        for item in sorted(directory.iterdir()):
            try:
                if item.name == "cleanup-result.json":
                    item.unlink()
                elif item.name == "operation.lock":
                    unused_locks.remove_if_unused(item, unused=lambda: True)
                elif item.suffix == ".ci-fix" and not item.with_suffix(".json").exists():
                    item.unlink()
                elif item.suffix == ".lock":
                    record = item.with_suffix(".json")
                    if not record.exists():
                        unused_locks.remove_if_unused(item, unused=lambda record=record: not record.exists())
                elif item.is_dir() and item.name.endswith("-integration"):
                    if not directory.joinpath(item.name.removesuffix("-integration") + ".json").exists():
                        shutil.rmtree(item)
                elif item.is_dir() and item.name == "reports":
                    for report in sorted(item.glob("lane-*.json")):
                        owner = _REPORT_LANE.match(report.name)
                        if owner is None or not directory.joinpath(f"{owner.group(0)}.json").exists():
                            report.unlink()
                    item.rmdir()
            except OSError:
                continue
        with contextlib.suppress(OSError):
            directory.rmdir()


_REPORT_LANE = re.compile(r"lane-(?:[0-9]{8}-[0-9]{6}-[0-9]{3}|[0-9]{2})(?=-[0-9])")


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
        raise ValueError(Check.DATA.explain("repoのGit共通ディレクトリが所有記録と異なる"))


def path_absent(path: pathlib.Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def repository_gone(record: dict[str, typing.Any]) -> bool:
    """リポジトリごと消え、未処置のWIも無い登録か。真なら、失う成果が無いため登録だけを外せる。  pyfltr: allow-comment

    権限やI/Oのエラーで不在を確かめられない時は、`path_absent`の例外をそのまま送出する。
    """
    if not all(path_absent(pathlib.Path(record[key])) for key in ("repo", "common_dir", "worktree")):
        return False
    current = allocation(dict(record))
    return set(current["lane_wis"]) <= set(current["processed_wis"])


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
    if recovered(record):
        # 中断済みの登録は作業ツリーを持たず、固定パスが再利用されても自分の作業ツリーとして扱わない。  # pyfltr: allow-comment
        return ResourceState(False, False, record["branch"] in branches(repo))
    worktree = pathlib.Path(record["worktree"])
    if repo == origin:
        registered = str(worktree) in worktrees(repo)
        exists = os.path.lexists(worktree)
    else:
        trees = git_worktrees.list_worktrees(repo, timeout=TIMEOUT, strict_locations=True)
        registered = any(entry.path.resolve() == worktree for entry in trees)
        exists = not path_absent(worktree)
    return ResourceState(exists, registered, record["branch"] in branches(repo))


def is_ancestor(tree: pathlib.Path, ancestor: str, descendant: str) -> bool:
    """`git merge-base --is-ancestor`の終了0を真、

    1を偽とし、それ以外の終了は祖先でないと扱わずに止める。  pyfltr: allow-comment
    """
    result = git_command.run(
        ["merge-base", "--is-ancestor", ancestor, descendant],
        tree,
        capture_output=True,
        text=True,
        check=False,
        timeout=TIMEOUT,
    )
    if result.returncode in {0, 1}:
        return result.returncode == 0
    raise ValueError(
        f"{ancestor}と{descendant}の祖先判定（git merge-base --is-ancestor）が終了{result.returncode}で失敗した:"
        f" {result.stderr.strip() or '診断なし'}。両方のOIDが{tree}にあるかを`git cat-file -e <OID>`で確かめる"
    )


def main_worktree(repo: pathlib.Path) -> pathlib.Path:
    main = git_worktrees.list_worktrees(repo, timeout=TIMEOUT)[0]
    if main.bare:
        raise ValueError(Check.MISTAKE.explain("repoが主作業ツリーを持たない。--worktreeで作成先を指定する"))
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


def branch_scope(repo: pathlib.Path, base_branch: str) -> str | None:
    """系統を登録したリポジトリでは統合先ブランチを作成先の名前に含める。  pyfltr: allow-comment"""
    try:
        settings = config_settings.repository_branch_settings()
        location = config_repositories.locate(repo) if settings else None
        registered = location is not None and location.repo_id in settings
    except OSError, UnicodeError, ValueError:
        registered = False
    return config_repositories.branch_slug(base_branch) if registered else None


def registered_branch(repo: pathlib.Path, branch: str) -> str:
    """作業branchのupstreamがoriginの登録した系統なら、その系統を返す。

    `--integration-worktree`の作業branch（`worktree-process-loop`など）は登録の系統に無く、
    そのまま上限の算出に使うと候補が0件になる。upstreamがないか登録になければ`branch`を返す。  pyfltr: allow-comment
    """
    try:
        settings = config_settings.repository_branch_settings()
        location = config_repositories.locate(repo) if settings else None
        registered = settings.get(location.repo_id) if location is not None else None
        if registered is None or branch in registered.branches:
            return branch
        if git(repo, "config", "--get", f"branch.{branch}.remote") != "origin":
            return branch
        upstream = git(repo, "config", "--get", f"branch.{branch}.merge").removeprefix("refs/heads/")
    except OSError, UnicodeError, ValueError:
        return branch
    return upstream if upstream in registered.branches else branch


def lane_limit(repo: pathlib.Path, base_branch: str) -> int:
    """レーン数の上限を、対象リポジトリ・系統の`RepositorySnapshot.lane_limit`から求める。

    選定原本の候補数は今回の割当だけに絞られることがあるため、全レーンで共有する枠の上限には使わない。
    originからリポジトリを特定できないときは、そこを対象とするWIがないため候補0件と同じ1とする。 pyfltr: allow-comment
    """
    from agent_toolkit._atk.wi import listing  # noqa: PLC0415

    try:
        location = config_repositories.locate(repo)
    except ValueError:
        location = None
    if location is None:
        return 1
    target = config_settings.ConfiguredRepository(
        location.repo_id,
        location.worktree,
        location.common_dir,
        base_branch if branch_scope(repo, base_branch) is not None else None,
    )
    return listing.configured_repo_snapshot(private_notes.default_private_notes(), (target,))[0].lane_limit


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


def allocation(record: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """割当のWI（`lane_wis`）・処置済みのWI（`processed_wis`）・すべて処置済みか（`integrated`）を返す。

    選定原本が読めればその値を使い、登録の割当の記録（`wis`）を同じ値へそろえる（呼び出し側が保存する）。
    選定原本が失効した後は、登録の`wis`と、統合で処置した`processed_wis`から導く。 pyfltr: allow-comment
    """
    legacy = record.pop("selection", None)
    if isinstance(legacy, dict) and "wis" not in record:
        record["wis"] = list(legacy.get("lane_wis", []))
        record["processed_wis"] = sorted({*record.get("processed_wis", []), *legacy.get("processed_wis", [])})
    finalized = (record.get("integration") or {}).get("phase") == "finalized"
    text = None
    if record.get("selection_file") is not None:
        try:
            text = pathlib.Path(record["selection_file"]).read_text(encoding="utf-8")
        except FileNotFoundError:
            text = None
    if text is not None:
        try:
            document = yaml.safe_load(text)
        except yaml.YAMLError as error:
            # 1つの選定原本の構文の誤りで、他のレーンの照会と回収まで止めない。  # pyfltr: allow-comment
            raise ValueError(f"選定原本を読み込めない: {record['selection_file']}: {error}") from error
        current = selection_snapshot(document, record["lane"])
        if current.get("unlisted") and finalized:
            current["integrated"] = True
        record["wis"] = current["lane_wis"]
        current["source"] = record["selection_file"]
        return current
    wis = sorted(record.get("wis", []))
    processed = sorted(set(record.get("processed_wis", [])) & set(wis))
    return {
        "lane_wis": wis,
        "processed_wis": processed,
        "integrated": finalized and len(processed) == len(wis),
        "source": None,
    }


def registered_wis(record: dict[str, typing.Any]) -> list[str]:
    """割当を探す時と表示に使うWI。選定原本を読めない割当は、登録に残る前回の割当で示す。  pyfltr: allow-comment"""
    try:
        return allocation(dict(record))["lane_wis"]
    except OSError, ValueError:
        return list(record.get("wis", []))


def foreign_leases(record: dict[str, typing.Any], callers: frozenset[str], *, local_only: bool = True) -> list[str]:
    """割当のWIのうち、操作する会話が持たないリースのprocessingの項目を説明つきで返す。

    `local_only=True`はローカルレーン資源の書込保護・所有判定用で、同一ホストの他会話リースだけを返す。
    `local_only=False`は統合対象検査・縮小後の残余検査用で、別ホストを含む他会話リースを返す。
    持つかは`atk wi`の操作と同じく、着手を記録した会話（委譲元を含む）の記録で判定する。
    終わった委譲先の所有を操作する会話が引き継ぐ時（`lease.inherited`）も、持つ側に数える。 pyfltr: allow-comment
    """
    return foreign_leases_for_wis(allocation(record)["lane_wis"], callers, local_only=local_only)


def foreign_leases_for_wis(wis: typing.Iterable[str], callers: frozenset[str], *, local_only: bool = True) -> list[str]:
    """指定WI集合のうち、操作する会話が持たないリースのprocessingの項目を説明つきで返す。  pyfltr: allow-comment"""
    notes = private_notes.default_private_notes()
    leases = _lease.current_leases(notes, list(wis))
    return list(_foreign_leases(notes, leases, callers, local_only=local_only).values())


def foreign_holders(wis: typing.Iterable[str], callers: frozenset[str]) -> dict[str, str]:
    """指定WI集合のうち、別の会話か別の場所が所有するprocessingの項目の名前から説明を引く辞書を返す。  pyfltr: allow-comment"""
    notes = private_notes.default_private_notes()
    return _foreign_leases(notes, _lease.current_leases(notes, list(wis)), callers, local_only=False)


def _foreign_leases(
    notes: pathlib.Path, leases: dict[str, _lease.Holder], callers: frozenset[str], *, local_only: bool = True
) -> dict[str, str]:
    here = _place.current()
    owned = {lease_id for session in callers for lease_id in _lease.held(session, notes).values()} if leases else set()
    return {
        name: f"{name}（会話{lease.session or '不明'}、場所{lease.place}）"
        for name, lease in sorted(leases.items())
        if lease.id not in owned
        and (
            (lease.place.same(here) and lease.session not in callers)
            if local_only
            else (not lease.place.same(here) or lease.session not in callers)
        )
        and not _lease.inherited(lease, callers)
    }


def delegate_sessions(wis: typing.Iterable[str]) -> list[str]:
    """担当一覧から消えた委譲先も、処理中のWIの所有からたどる。  pyfltr: allow-comment"""
    leases = _lease.current_leases(private_notes.default_private_notes(), list(wis))
    return sorted(
        {
            owner.session
            for owner in leases.values()
            if isinstance(owner, _lease.Owner) and owner.kind is _lease.Kind.DELEGATE and owner.session
        }
    )


def processing_wis(record: dict[str, typing.Any]) -> list[str]:
    return sorted(_lease.current_leases(private_notes.default_private_notes(), allocation(record)["lane_wis"]))


def owned_lane_wis(record: dict[str, typing.Any], callers: frozenset[str]) -> list[str] | None:
    """リースが1件以上ありすべてを呼出元が持つレーンの割当を返す。  pyfltr: allow-comment"""
    state, wis = lane_wi_ownership(record, callers)
    return wis if state == "owned" else None


def lane_wi_ownership(
    record: dict[str, typing.Any], callers: frozenset[str]
) -> tuple[typing.Literal["owned", "unleased", "foreign"], list[str]]:
    """1回のリース照会で、所有・リースなし・外部所有と割当を返す。pyfltr: allow-comment"""
    notes = private_notes.default_private_notes()
    wis = list(allocation(record)["lane_wis"])
    leases = _lease.current_leases(notes, wis)
    if not leases:
        return "unleased", wis
    return ("foreign" if _foreign_leases(notes, leases, callers, local_only=True) else "owned"), wis


OBSERVATION_HANDOFF_KEY = "observation_handoff"


def handoff_observations(record_path: pathlib.Path, names: set[str]) -> list[str]:
    """選定原本を持たない最終化済みの割当から、公開後の観測を待つWIを外し、外したWIを登録へ残す。

    選定原本を持つ割当は`pick-wi-check --handoff-observation`で選定原本へ観測担当を記録する。
    外したWIは割当のWI（`allocation`の`lane_wis`）に入らないため、`atk lane delete`の保持の理由から外れる。
    WIの状態・リース・観測の記録はprivate-notesにあり、この操作と回収で変わらない。 pyfltr: allow-comment
    """
    with lane_locked(record_path, blocking=False):
        record = json.loads(record_path.read_text(encoding="utf-8"))
        lane = record.get("lane")
        if record.get("selection_file") is not None:
            raise ValueError(
                Check.MISTAKE.explain(
                    f"{lane}は選定原本を持つ。"
                    "`pick-wi-check --handoff-observation <WI> --output <選定原本>`で観測担当を記録する"
                )
            )
        if (record.get("integration") or {}).get("phase") != "finalized":
            raise ValueError(Check.MISTAKE.explain(f"{lane}は統合を終えていない。公開後の観測は統合と最終化の後に引き取る"))
        wis = set(record.get("wis", []))
        if missing := sorted(names - wis):
            raise ValueError(Check.MISTAKE.explain(f"{lane}の割当に無いWI: {', '.join(missing)}"))
        record["wis"] = sorted(wis - names)
        record[OBSERVATION_HANDOFF_KEY] = sorted({*record.get(OBSERVATION_HANDOFF_KEY, []), *names})
        save(record_path, record)
    return sorted(names)


RETURNED_KEY = "returned_wis"
_SETTLED_STATES = frozenset({"adopted", "rejected"})


def record_returns(names: set[str], at: float) -> list[str]:
    """明示的にinboxへ戻したWIを、そのWIを割り当てた登録へ返却として残し、残した割当識別子を返す。

    回収の判定（`settled_wis`）が、成果を残さずに返したWIを割当の処置済みと見分けるための記録である。
    統合中で登録を書けない割当では例外になり、記録の無い割当は回収が従来どおり保持する。 pyfltr: allow-comment
    """
    recorded: list[str] = []
    for row in list_resources()["records"]:
        if not names & set(registered_wis(row["record"])):
            continue
        path = pathlib.Path(row["record_path"])
        with lane_locked(path, blocking=False):
            record = json.loads(path.read_text(encoding="utf-8"))
            returned = names & set(allocation(dict(record))["lane_wis"])
            if not returned:
                continue
            kept = [entry for entry in record.get(RETURNED_KEY, []) if entry.get("wi") not in returned]
            record[RETURNED_KEY] = [*kept, *({"wi": name, "at": at} for name in sorted(returned))]
            save(path, record)
        recorded.append(str(record.get("lane")))
    return recorded


def _returned_at(record: dict[str, typing.Any]) -> dict[str, float]:
    return {
        str(entry["wi"]): float(entry["at"])
        for entry in record.get(RETURNED_KEY, [])
        if isinstance(entry, dict) and isinstance(entry.get("wi"), str) and isinstance(entry.get("at"), (int, float))
    }


def taken_elsewhere(record: dict[str, typing.Any]) -> set[str]:
    """このレーンが返却し、別の場所が着手したWIを返す。  pyfltr: allow-comment"""
    returned = _returned_at(record)
    if not returned:
        return set()
    here = _place.current()
    leases = _lease.current_leases(private_notes.default_private_notes(), list(returned))
    return {name for name, lease in leases.items() if lease.place.host and not lease.place.same(here)}


def settled_wis(record: dict[str, typing.Any], names: set[str]) -> set[str]:
    """統合の記録の外で処置を終えた割当のWIを返す。

    今の採否が確定したWI、返却の後に着手し直していないinboxのWI、返却の後に別の場所が着手したWIを数える。

    統合入力で採否を省いたWIを後から採否したり、成果を残さずに返したりしたレーンを、強制なしで回収できるようにする。
    状態・着手の時刻を読めないWIは処置済みに数えず、回収を保持させる。 pyfltr: allow-comment
    """
    notes = private_notes.default_private_notes()
    returned = _returned_at(record)
    settled = taken_elsewhere(record) & names
    inbox: list[pathlib.Path] = []
    for name in names:
        path = _lease.unique_dated_entry_path(notes, name)
        try:
            parsed = None if path is None else _lease.parse_frontmatter(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        state = None if parsed is None else parsed[0].get("state")
        if state in _SETTLED_STATES:
            settled.add(name)
        elif state == "inbox" and name in returned and path is not None:
            inbox.append(path)
    starts = _lease.last_start_times(notes, inbox) if inbox else {}
    for path in inbox:
        started = starts.get(path.name)
        if started is not None and started.timestamp() <= returned[path.name]:
            settled.add(path.name)
    return settled


def require_writable(record: dict[str, typing.Any], callers: frozenset[str]) -> None:
    """ローカルレーン資源の書込保護。同一ホストの他会話リースがあれば拒否する。  pyfltr: allow-comment"""
    if foreign := foreign_leases(record, callers, local_only=True):
        raise ValueError(
            Check.OWNER.explain(
                f"割当{record['lane']}のWIを別の会話がリース中: {', '.join(foreign)}。"
                "そのWIのリースを持つ会話から操作するか、"
                "リースの解放（期限切れか所有者の終了）を`atk wi list`で確かめてから再実行する"
            )
        )


def require_integrable_leases(record: dict[str, typing.Any], callers: frozenset[str]) -> None:
    """統合対象の他会話リース検査。

    別ホストを含む他会話リースがあれば拒否し、割当から外す手順を案内する。  pyfltr: allow-comment
    """
    if foreign := foreign_leases(record, callers, local_only=False):
        raise ValueError(
            Check.OWNER.explain(
                f"割当{record['lane']}のWIを別の会話がリース中: {', '.join(foreign)}。"
                f"統合対象から外すには、`atk lane create --repo {record['repo']} --base-branch {record['base_branch']} "
                f"--lane {record['lane']} --wi <残るWI>`で割当を縮小してから再実行する"
                "（同一ホストの他会話リースを外す場合は、作業ツリーに稼働がないことを確かめて`--force`を付ける）"
            )
        )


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
    checks = {
        key: {**check, "evidence": check.get("evidence") or state.get("plan_saves", {}).get(key, {}).get("evidence")}
        for key, check in state.get("plan_save_checks", {}).items()
    }
    return {
        key: state[key] for key in ("phase", "old_head", "new_head", "integrated_head", "finalization_values") if key in state
    } | {
        "results": {key: command_receipt(value) for key, value in state.get("results", {}).items() if isinstance(value, dict)},
        **({"plan_save_checks": checks} if checks else {}),
    }


# 受領記録へ後から足した欄。旧版が保存した受領記録には無い。  pyfltr: allow-comment
RECEIPT_MEASUREMENTS = ("timing", "argv_digest", "failed_tests", "running")


def command_receipt(observed: Mapping[str, object]) -> dict[str, typing.Any]:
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
            "narrowed_from",
            "wi_transition",
            *RECEIPT_MEASUREMENTS,
        )
        if key in observed
    }


def commands(path: pathlib.Path | None) -> dict[str, list[str]]:
    if path is None:
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) - {"create", "prepare", "delete", "prepare_outputs"}:
        raise ValueError(
            Check.MISTAKE.explain(
                "手順ファイルはcreate・prepare・deleteのargvと任意のprepare_outputsを持つJSON objectで指定する"
            )
        )
    for key, argv in value.items():
        if key == "prepare_outputs":
            if not isinstance(argv, list) or not all(isinstance(path, str) for path in argv):
                raise ValueError(Check.MISTAKE.explain("prepare_outputsはworktree相対パスの文字列配列で指定する"))
            for raw in argv:
                lane_prepare_outputs.relative_path(raw)
            continue
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            raise ValueError(Check.MISTAKE.explain("各手順は空でない文字列のargv配列で指定する"))
    return value


def run_procedure(argv: list[str], fields: Mapping[str, str], timeout: float) -> tuple[dict[str, typing.Any], int, str | None]:
    """手順のargvの差込欄を埋め、元の作業ツリーで実行する。  pyfltr: allow-comment"""
    expanded = []
    for argument in argv:
        for name, value in fields.items():
            argument = argument.replace("{" + name + "}", value)
        expanded.append(argument)
    observed, code, failure = run_command.execute(expanded, pathlib.Path(fields["repo"]), timeout, capture_inputs=False)
    return command_receipt(observed), code, failure


def procedure(record: dict[str, typing.Any], phase: str) -> None:
    argv = record["commands"].get(phase)
    if argv is None:
        return
    fields = {name: record[name] for name in ("repo", "worktree", "branch", "lane")}
    observed, code, failure = run_procedure(argv, fields, record["procedure_timeout"])
    record.setdefault("procedure_results", {})[phase] = observed
    save(pathlib.Path(record["record_path"]), record)
    if code:
        raise ValueError(f"{phase}手順が終了{code}: {failure or observed['record_path']}。手順を直して同じ操作を再実行する")


def hook_diagnostics(record: dict[str, typing.Any], event: str) -> pathlib.Path:
    """操作ごとの診断を期限付き領域へ置き、既存所有記録へ最新の所在を残す。"""
    directory = managed_temp.create_managed_temp("worktree-hook")
    record.setdefault("hook_diagnostics", {})[event] = str(directory)
    save(pathlib.Path(record["record_path"]), record)
    return directory


DEFAULT_TIMEOUT = 600
"""固有手順・timeoutのないhook・統合の最終化操作の上限秒数の既定値。  pyfltr: allow-comment"""


def positive_timeout(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain("上限秒数は有限の正の値で指定する"))
    return seconds


def record_summary(record: dict[str, typing.Any]) -> dict[str, typing.Any]:
    if not isinstance(outputs := record.get("prepare_outputs"), dict):
        return record
    # 依存ツリーの全ファイルをCLIへ出さず、詳細はrecord_pathの原本に残す。  # pyfltr: allow-comment
    entries = outputs.get("entries")
    summary = {"roots": outputs.get("roots", []), "entry_count": len(entries) if isinstance(entries, dict) else 0}
    return {**record, "prepare_outputs": summary}


def list_resources() -> dict[str, typing.Any]:
    root = lanes_root()
    records: list[dict[str, typing.Any]] = []
    errors: list[dict[str, typing.Any]] = []
    for directory in sorted(root.iterdir()) if root.is_dir() else []:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("lane-*.json")):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    raise ValueError(Check.MISTAKE.explain("登録はJSON objectである必要がある"))
                records.append({"record_path": str(path), "record": record_summary(value)})
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError, ValueError) as error:
                errors.append({"record_path": str(path), "reason": str(error)})
    return {"records": records, "errors": errors}
