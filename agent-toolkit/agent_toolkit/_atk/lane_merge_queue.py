"""列はprivate-notesの`merge_branch`を持つAWIで、別の保存先は持たない。
どこまで済んだかはGitとWIの状態だけで決めるため、途中で止まっても同じ操作の再実行が続きから終える。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import datetime
import functools
import os
import pathlib
import re
import subprocess
import typing
from collections.abc import Collection, Generator, Mapping, Sequence

from agent_toolkit._atk import lane_merge_preflight, lane_records, lane_settlement
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.merge_queue_settings import settings
from agent_toolkit._atk.wi import (
    branches,
    conflict_copy,
    entries,
    entry_index,
    frontmatter,
    partial_record,
    readiness,
    rework,
    sync,
    user_comment,
)
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi.constants import (
    WI_ACTIVE_STATES,
    WI_MERGE_KEYS,
    WI_PRIORITY_KEY,
    WI_STATE_INBOX,
    WI_STATES,
    WI_TYPE_AWI,
    priority_of,
)
from agent_toolkit._atk.wi.formatters import parse_target_repo
from agent_toolkit._atk.wi.mutations.transitions import transition_entries
from agent_toolkit._common import delegated_session, display_time, inherited_venv, process_tree
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations

_HEAD_LINE = re.compile(r"^先端: ([0-9a-f]{40})\s*$", re.MULTILINE)
_REVERT_LINE = re.compile(r"^取り消すcommit: [0-9a-f]{40}\b", re.MULTILINE | re.ASCII)
_RETURN_HEADING = "## 列から戻した変更"
_CONTINUED = "続きのブランチ: `{branch}`"
# 2026年12月25日までに戻したWIの本文に残る行。 pyfltr: allow-comment(外部制約)
_CONTINUED_BEFORE_RENAME = "続きの\u679d: `{branch}`"
_CARRIED_LINE = re.compile(r"^統合先: ([0-9a-f]{40})$", re.MULTILINE)
_VERIFY_SECONDS = 3600
_OUTPUT_LENGTH = 3000
_ERROR_LENGTH = 1000

PASSED = 0
FAILED = 1
PENDING = 75
REBUILD = 4
_NEXT_ACTIONS = {
    PENDING: "同じ引数で再実行し、続きを待つ",
    REBUILD: "出力の理由に従い、最新の統合先を取り込んだ先端で検証し直す（変更は担当へ戻さない）",
}


class Entry(typing.TypedDict):
    branch: str
    head: str
    wis: list[str]
    priority: str
    revert: bool
    since: str
    returns: int
    landed: bool


class Unfit(typing.TypedDict):
    branch: str
    wis: list[str]
    reason: str


class Queue(typing.TypedDict):
    target_branch: str
    base: str
    entries: list[Entry]
    unfit: list[Unfit]
    waiting: list[Unfit]


def _fetch_base(tree: pathlib.Path, base_branch: str) -> str:
    return _fetch_tips(tree, base_branch, ())[base_branch]


def _fetch_tips(tree: pathlib.Path, base_branch: str, branches_to_check: Collection[str]) -> dict[str, str]:
    # 統合先の作業ツリーでは、ほかの担当も`FETCH_HEAD`を使うため、読みも書きもしない。 pyfltr: allow-comment(判断の理由)
    ref = f"refs/heads/{base_branch}"
    # 統合先の取得中に更新された提出先も照合する。 pyfltr: allow-comment(判断の理由)
    lane_records.git(tree, "fetch", "--no-tags", "--no-write-fetch-head", "origin", ref)
    listed = lane_records.git(
        tree, "ls-remote", "--refs", "--exit-code", "origin", ref, *(f"refs/heads/{branch}" for branch in branches_to_check)
    )
    tips = {name.removeprefix("refs/heads/"): oid for oid, _, name in (line.partition("\t") for line in listed.splitlines())}
    if base_branch not in tips:
        raise ValueError(f"originに統合先の{ref}がない")
    # 取得後に統合先が進んだ時も、照合した時点のコミットで祖先を判定する。 pyfltr: allow-comment(判断の理由)
    try:
        lane_records.git(tree, "cat-file", "-e", f"{tips[base_branch]}^{{commit}}")
    except ValueError:
        lane_records.git(tree, "fetch", "--no-tags", "--no-write-fetch-head", "origin", tips[base_branch])
    return tips


def _require_publisher(repository: str) -> None:
    # publisher_gateは常駐のコードを読み込み、常駐はこのモジュールを読み込む。 pyfltr: allow-comment(判断の理由)
    from agent_toolkit._atk import publisher_gate  # noqa: PLC0415

    publisher_gate.require_publisher(repository)


def _repository(tree: pathlib.Path) -> str:
    repository = git_remote.resolve_repo_identifier(str(tree))
    if not repository:
        raise ValueError("originから対象リポジトリを確定できない")
    return repository


def recorded_head(text: str) -> str | None:
    """やり直した引き渡しでは後の記録が有効である。 pyfltr: allow-comment(判断の理由)"""
    heads = _HEAD_LINE.findall(text)
    return heads[-1] if heads else None


def _read(
    repository: str, base_branch: str | None, scan: entry_index.CliScan | None = None
) -> dict[str, list[tuple[str, str, str]]]:
    registry = branches.registry()
    groups: dict[str, list[tuple[str, str, str]]] = {}
    notes = locations.private_notes_root()
    for path, _, text, state, _ in entries.iter_entries(
        notes, WI_ACTIVE_STATES, repository, WI_TYPE_AWI, indexed=True if scan is None else scan, archive_states=()
    ):
        data, _ = frontmatter.parse_frontmatter(text) or ({}, "")
        branch = str(data.get("merge_branch") or "").strip()
        if branch and branches.effective(text, repository, registry) in {None, base_branch}:
            groups.setdefault(branch, []).append((path.name, state, text))
    return groups


@functools.cache
def _watched_index(notes: pathlib.Path) -> entry_index.EntryIndex:
    """スーパーバイザーがリポジトリごとに毎分確かめるため、索引をプロセスの間は持ち、変わったWIだけを読む。
    全件の本文を毎回照合すると、何も起きていない間もCPUを使い続ける。 pyfltr: allow-comment(判断の理由)
    """
    return entry_index.EntryIndex(notes, cache_path=entry_index.default_cache_path(), save=False)


def _read_watched(
    repository: str, base_branch: str | None, rows: list[entry_index.IndexedEntry]
) -> dict[str, list[tuple[str, str, str]]]:
    matcher = wi_filters.TargetRepoMatcher(repository)
    registry = branches.registry()
    groups: dict[str, list[tuple[str, str, str]]] = {}
    for row in rows:
        branch = str(row.metadata.get("merge_branch") or "").strip()
        if row.state not in WI_ACTIVE_STATES or not branch or row.kind != WI_TYPE_AWI:
            continue
        repo = parse_target_repo(row.text)
        if matcher.matches(repo) and branches.effective(row.text, repository, registry) in {None, base_branch}:
            groups.setdefault(branch, []).append((row.path.name, row.state, row.text))
    return groups


def waiting_branches(repository: str, base_branch: str | None) -> list[str]:
    """担当を起こすかを決めるため、通信せずにWIだけを読む。 pyfltr: allow-comment(判断の理由)"""
    notes = locations.private_notes_root()
    rows, warnings = _watched_index(notes).scan(WI_STATES)
    if warnings:
        scan = entry_index.EntryIndex.scan_cli(notes)
        watched = _read(repository, base_branch, scan)
        rows, warnings = scan.rows, scan.warnings
    else:
        watched = _read_watched(repository, base_branch, rows)
    groups = {branch: items for branch, items in watched.items() if all(state == WI_STATE_INBOX for _, state, _ in items)}
    if not groups:
        return []
    blocked = _waits(groups, rows, warnings)
    return sorted(branch for branch, rows in groups.items() if not any(name in blocked for name, _, _ in rows))


def unfinished_branches(repository: str, base_branch: str) -> list[str]:
    """`waiting_branches`が除く、検証中のブランチと依存などで待つブランチも含む。 pyfltr: allow-comment(連動先)"""
    scan = entry_index.EntryIndex.scan_cli(locations.private_notes_root())
    if scan.warnings:
        raise ValueError(f"WIの読み込みで警告が{len(scan.warnings)}件ある: {scan.warnings[0]}")
    return sorted(_read(repository, base_branch, scan))


def _waits(
    groups: dict[str, list[tuple[str, str, str]]], rows: list[entry_index.IndexedEntry], warnings: list[dict[str, str]]
) -> dict[str, str]:
    """同じブランチで一緒に入る先行は、変更を入れるのを待つ理由ではない。 pyfltr: allow-comment(判断の理由)"""
    names = [name for rows in groups.values() for name, _, _ in rows]
    branch_names = [frozenset(name for name, _, _ in rows) for rows in groups.values()]
    notes = locations.private_notes_root()
    if warnings:
        raise ValueError(f"読めないWIがあるため、待ちを確かめられない: {'、'.join(map(str, warnings))}")
    cache: dict[str, str | None] = {}
    result = readiness.calculate_readiness(
        notes,
        None,
        snapshot=readiness.snapshot_from_index(rows, resolver_cache=cache),
        branch_settings=branches.registry(),
        resolver_cache=cache,
        landing_together={name: branch for branch in branch_names for name in branch},
    )
    ready, reasons = set(result.ready), result.blocked_reasons
    return {name: reasons.get(name, "まだ始められない") for name in names if name not in ready}


def _unfit_reason(
    tree: pathlib.Path, base_branch: str, rows: Sequence[tuple[str, str, str]], tip: str, *, landed: bool
) -> str | None:
    notes = locations.private_notes_root()
    for name, _, text in rows:
        if not landed and (copies := conflict_copy.pending(notes, name)):
            kept = "、".join(copies)
            return f"{name}: 変更の写しが添付に残る（{kept}）。{conflict_copy.next_action(name, copies)}"
        if (problem := lane_merge_preflight.problem(name, text, tree, base_branch, landed=landed)) is not None:
            return problem.reason
        if landed:
            continue
        recorded = recorded_head(text)
        if recorded is None:
            return f"{name}: レビューを通した先端（`先端: <完全OID>`の行）が本文にない"
        if recorded != tip:
            return f"{name}: ブランチの先端{tip or '（ブランチがない）'}が、レビューを通した{recorded}と違う"
    return None


def queue(tree: pathlib.Path, base_branch: str | None) -> Queue:
    """ほかの場所での取り消しやコメントを見落とさないよう、WIを同期してから読む。 pyfltr: allow-comment(判断の理由)"""
    repository = _repository(tree)
    if base_branch is None:
        base_branch = publication_scope.merge_target(repository)
        if base_branch is None:
            raise ActionableError(
                f"{repository}の統合先ブランチを決められない", next_action="`--target-branch <統合先ブランチ>`を指定する"
            )
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(locations.private_notes_root(), push_pending=True):
        pass
    scan = entry_index.EntryIndex.scan_cli(locations.private_notes_root())
    groups = _read(repository, base_branch, scan)
    tips = _fetch_tips(tree, base_branch, groups)
    base = tips[base_branch]
    result: Queue = {"target_branch": base_branch, "base": base, "entries": [], "unfit": [], "waiting": []}
    if not groups:
        return result
    blocked = _waits(groups, scan.rows, scan.warnings)
    for branch, rows in groups.items():
        names = sorted(name for name, _, _ in rows)
        if busy := [f"{name}（{state}）" for name, state, _ in rows if state != WI_STATE_INBOX]:
            result["waiting"].append({"branch": branch, "wis": names, "reason": f"割り当て中か保留: {'、'.join(busy)}"})
            continue
        recorded = {recorded_head(text) for _, _, text in rows}
        head = recorded.pop() if len(recorded) == 1 else None
        landed = head is not None and _contains(tree, branch, head, base, tips)
        if not landed and (waits := [f"{name}（{blocked[name]}）" for name in names if name in blocked]):
            result["waiting"].append({"branch": branch, "wis": names, "reason": f"待ちがある: {'、'.join(waits)}"})
            continue
        if (reason := _unfit_reason(tree, base_branch, rows, tips.get(branch, ""), landed=landed)) is not None:
            result["unfit"].append({"branch": branch, "wis": names, "reason": reason})
            continue
        assert head is not None
        texts = [text for _, _, text in rows]
        result["entries"].append(
            {
                "branch": branch,
                "head": head,
                "wis": names,
                "priority": "high" if any(_priority(text) == "high" for text in texts) else "normal",
                "revert": any(_REVERT_LINE.search(text) for text in texts),
                "since": min(names),
                "returns": max(text.count(_RETURN_HEADING) for text in texts),
                "landed": landed,
            }
        )
    result["entries"].sort(key=lambda item: (not item["landed"], not item["revert"], item["priority"] != "high", item["since"]))
    return result


def _priority(text: str) -> str:
    return priority_of((frontmatter.parse_frontmatter(text) or ({}, ""))[0])


def _contains(tree: pathlib.Path, branch: str, head: str, base: str, tips: dict[str, str]) -> bool:
    if git_command.run(["cat-file", "-e", f"{head}^{{commit}}"], tree, capture_output=True, check=False).returncode:
        if tips.get(branch) != head:
            return False
        lane_records.git(tree, "fetch", "--no-tags", "--no-write-fetch-head", "origin", f"refs/heads/{branch}")
    return lane_records.is_ancestor(tree, head, base)


def _shown_commit(tree: pathlib.Path, revision: str) -> str:
    try:
        return (git_command.query(["rev-parse", "--verify", revision], tree, absent=(128,)) or "").strip()
    except OSError, subprocess.SubprocessError:
        return ""


@contextlib.contextmanager
def _checking_place(tree: pathlib.Path, *, suspect: typing.Callable[[], bool] = lambda: True) -> Generator[None]:
    """場所を取り違えた担当は、断られた理由だけを見ると正しい候補を作り直す。 pyfltr: allow-comment(判断の理由)"""
    try:
        yield
    except ValueError as error:
        if not suspect():
            raise
        head = _shown_commit(tree, "HEAD")
        checked = f"候補として調べたHEAD: {head}\n" if head else ""
        raise ActionableError(
            f"{error}\n{checked}候補として調べた場所: {tree}",
            next_action="調べた場所が候補の作業ツリーでなければ、候補は作り直さず、"
            "候補の作業ツリーを`--worktree`に指定して実行し直す。"
            f"候補の作業ツリーであれば、{for_error(error)}",
        ) from error


def _verify_merges(tree: pathlib.Path, base: str, candidate: str, heads: set[str]) -> None:
    current = candidate
    while current != base:
        if current in heads and lane_records.is_ancestor(tree, base, current):
            break
        parents = lane_records.git(tree, "show", "-s", "--format=%P", current).split()
        if len(parents) != 2 or parents[1] not in heads:
            raise ActionableError(
                Check.AUTHORITY.explain(f"候補に、渡されたブランチのマージでないコミットがある: {current}"),
                next_action="最新の統合先から、渡されたブランチを1本ずつ"
                f"`git -C {tree} merge --no-ff`でマージして候補を作り直す",
            )
        merged = git_command.run(["merge-tree", "--write-tree", *parents], tree, capture_output=True, text=True, check=False)
        expected = merged.stdout.partition("\n")[0]
        if merged.returncode or expected != lane_records.git(tree, "rev-parse", f"{current}^{{tree}}"):
            raise ActionableError(
                Check.AUTHORITY.explain(f"候補のマージ {current}の中身が、Gitの自動のマージと違う"),
                next_action="競合を直した変更は入れず、担当へ戻す",
            )
        current = parents[0]
    if left := [head for head in sorted(heads) if not lane_records.is_ancestor(tree, head, candidate)]:
        raise ActionableError(
            Check.MISTAKE.explain(f"入れると指定したブランチの先端が候補にない: {'、'.join(left)}"),
            next_action="指定したブランチを全部マージして候補を作り直すか、候補に入れたブランチだけを`--branch`に指定する",
        )


def unrecorded(tree: pathlib.Path, commits: Mapping[str, Collection[str]]) -> list[str]:
    """渡す変更に含まれる別のWIのうち、途中成果の記録がコミットを全部含まないものを返す。
    マージキューから戻す前の記録は、外した変更をもう一度通すため使わない。 pyfltr: allow-comment(判断の理由)
    """
    notes = locations.private_notes_root()
    found = entries.read_named_entries(notes, [(name, name) for name in commits], target_repo=None)[0] if commits else []
    texts = {path.name: text for path, _, text, _, _ in found}
    return sorted(
        name
        for name, oids in commits.items()
        if not lane_settlement.covered(tree, oids, partial_record.heads(_since_return(texts.get(name, ""))))
    )


def _since_return(text: str) -> str:
    return text[max(text.rfind(_RETURN_HEADING), 0) :]


def _verify_wis(tree: pathlib.Path, base: str, candidate: str, names: set[str]) -> None:
    traced = lane_settlement.wi_commits(tree, base, candidate)
    if extra := unrecorded(tree, {name: oids for name, oids in traced.items() if name not in names}):
        raise ActionableError(
            Check.AUTHORITY.explain(
                f"入れると指定していないWIのコミットが候補にあり、途中成果の記録もない: {'、'.join(extra)}"
            ),
            next_action="そのコミットを含むブランチを外して候補を作り直す",
        )


def _run_check(tree: pathlib.Path, argv: Sequence[str], *, priority: bool = False) -> tuple[int | None, str]:
    environment = os.environ.copy()
    # 担当の会話から引き継いだ配布版のコードでなく、候補のコードで検証する。 pyfltr: allow-comment(判断の理由)
    inherited_venv.strip_inherited_venv(environment)
    inherited_venv.strip_distribution_pythonpath(environment, keep_under=tree)
    if priority:
        environment[delegated_session.SLOT_PRIORITY_ENV] = "1"
    try:
        completed = process_tree.run_with_timeout(
            argv,
            cwd=tree,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_VERIFY_SECONDS,
        )
        # 失敗の説明がある標準出力を、標準エラーの待機の案内が押し出さないようにする。
        # pyfltr: allow-comment(判断の理由)
        output = f"{completed.stdout.strip()[-_OUTPUT_LENGTH:]}\n{completed.stderr.strip()[-_ERROR_LENGTH:]}".strip()
        return completed.returncode, output
    except (OSError, subprocess.SubprocessError) as error:
        return None, str(error)


def verify(tree: pathlib.Path, argv: list[str], candidate: str, *, priority: bool = False) -> None:
    code, output = _run_check(tree, [*argv, candidate], priority=priority)
    if code == PASSED:
        return
    judged = {FAILED: "不合格", PENDING: "まだ終わっていない", REBUILD: "作り直しが要る"}.get(
        -1 if code is None else code, "判定できない"
    )
    raise ActionableError(
        f"候補{candidate}の検証は「{judged}」（終了{code}）。\n{output}",
        next_action=_NEXT_ACTIONS.get(
            -1 if code is None else code,
            "出力の失敗を読み、不合格なら変更を直すか担当へ戻す。判定できない時は、理由を取り除いてから同じ引数で再実行する",
        ),
    )


def _carried_tip(tree: pathlib.Path, base_branch: str, base: str, candidate: str, carry: Sequence[str]) -> str:
    """リリースの採番の戻しなど、検証の結果が変わらない変更だけで統合先が進んだ時は、候補の検証を続けて使う。
    pyfltr: allow-comment(判断の理由)
    """
    if not carry:
        if (tip := _fetch_base(tree, base_branch)) != base:
            raise _moved(base_branch, base, f"{tip}へ")
        return base
    code, output = _run_check(tree, [*carry, base, candidate])
    if code == PASSED and (found := _CARRIED_LINE.search(output)) is not None:
        return found[1]
    if code == REBUILD:
        raise _moved(base_branch, base, "", output)
    raise ActionableError(
        f"{base_branch}へ入れられる状態かを確かめられない（終了{code}）。入れていない\n{output}",
        next_action=_NEXT_ACTIONS[PENDING] if code == PENDING else "理由を取り除いてから同じ引数で再実行する",
    )


def _moved(base_branch: str, base: str, tip: str, output: str = "") -> ActionableError:
    return ActionableError(
        f"{base_branch}が{base}から{tip}進んだ。入れていない\n{output}".rstrip(),
        next_action="最新の統合先から候補を作り直し、検証からやり直す",
    )


def _joined(tree: pathlib.Path, base_branch: str, tip: str, candidate: str) -> str:
    merged = git_command.run(["merge-tree", "--write-tree", tip, candidate], tree, capture_output=True, text=True, check=False)
    if merged.returncode:
        raise ActionableError(
            f"候補{candidate}が、検証の間に{base_branch}へ入った変更（{tip}）と競合した。入れていない",
            next_action=f"{tip}から候補を作り直し、検証からやり直す",
        )
    message = f"Merge commit '{candidate}' into {base_branch}"
    contents = merged.stdout.partition("\n")[0]
    return lane_records.git(tree, "commit-tree", contents, "-p", tip, "-p", candidate, "-m", message)


def _dirty_candidate(tree: pathlib.Path, base_branch: str) -> ActionableError:
    conflicts = lane_records.git(tree, "-c", "core.quotePath=false", "diff", "--name-only", "--diff-filter=U")
    if not conflicts:
        return ActionableError(
            Check.MISTAKE.explain("候補の作業ツリーに未コミットの変更がある"),
            next_action=f"`git -C {tree} status`で変更の出所を確かめ、なくしてから同じ引数で再実行する",
        )
    reason = f"候補の作業ツリーに未解決の競合がある:\n{conflicts}"
    head = _shown_commit(tree, "MERGE_HEAD")
    if not head:
        return ActionableError(
            Check.MISTAKE.explain(reason), next_action=f"`git -C {tree} status`で進行中の操作を確認してください"
        )
    return ActionableError(
        Check.MISTAKE.explain(f"{reason}\nマージ中のブランチの先端: {head}"),
        next_action="候補の作業ツリーで`git merge --abort`を実行し、競合相手とファイル名を理由のファイルに書いて、"
        f"`atk lane unqueue --worktree . --target-branch {base_branch} "
        "--branch <マージ中だったブランチ名> --reason-file <理由のファイル>`で担当へ戻してください",
    )


def land(tree: pathlib.Path, base_branch: str, *, base: str, chosen: Sequence[str]) -> dict[str, typing.Any]:
    with _checking_place(tree):
        repository = _repository(tree)
    _require_publisher(repository)
    with _checking_place(tree):
        candidate = lane_records.git(tree, "rev-parse", "HEAD")
        if lane_records.git(tree, "status", "--porcelain"):
            raise _dirty_candidate(tree, base_branch)
    # 通信の失敗や待ちは、このリポジトリのブランチなら場所と関係がない。 pyfltr: allow-comment(判断の理由)
    with _checking_place(tree, suspect=lambda: not set(chosen) <= _read(repository, base_branch).keys()):
        items = _chosen(queue(tree, base_branch), chosen)
    pushed = False
    if any(not item["landed"] for item in items):
        if (config := settings(tree, base)) is None:
            raise ValueError(
                Check.MISTAKE.explain("このリポジトリはマージキューを使う設定がない（[tool.agent-toolkit.merge-queue]）")
            )
        _carried_tip(tree, base_branch, base, candidate, config.carry)
        names = {name for item in items for name in item["wis"]}
        with _checking_place(tree):
            _verify_merges(tree, base, candidate, {item["head"] for item in items})
            _verify_wis(tree, base, candidate, names)
        # マージキューは1本ずつ進み、枠を待つ遅れが後ろの全部のブランチに及ぶ。 pyfltr: allow-comment(判断の理由)
        verify(tree, config.verification, candidate, priority=True)
        # リリースの戻しを待つ間の取り消しも見つけるため、待ってから読み直す。 pyfltr: allow-comment(判断の理由)
        tip = _carried_tip(tree, base_branch, base, candidate, config.carry)
        # 検証を待つ間に、取り消し・コメント・ブランチの更新があった変更は入れない。 pyfltr: allow-comment(判断の理由)
        if _chosen(queue(tree, base_branch), chosen) != items:
            raise ActionableError(
                "検証の間に、入れる変更のWIかブランチが変わった。入れていない",
                next_action="マージキューの一覧を読み直し、残る変更で候補を作り直す",
            )
        _verify_wis(tree, base, candidate, names)
        ref = f"refs/heads/{base_branch}"
        if tip != base:
            candidate = _joined(tree, base_branch, tip, candidate)
        try:
            lane_records.git(
                tree, "push", "--no-follow-tags", f"--force-with-lease={ref}:{tip}", "origin", f"{candidate}:{ref}"
            )
        except ValueError as error:
            raise ActionableError(
                f"{base_branch}へのプッシュが断られた。入れていない\n{error}",
                next_action="候補は作り直さず、同じ引数で1回再実行する（検証の結果は使われる）。また断られたら、出力の理由を取り除く",
            ) from error
        pushed = True
    settled = _settle(tree, repository, base_branch, items)
    left = [problem for item in items if (problem := _delete_branch(tree, item)) is not None]
    if (problem := advance_checkout(tree, base_branch)) is not None:
        left.append(problem)
    return {"landed": candidate, "pushed": pushed, **settled, "warnings": left}


def _delete_branch(tree: pathlib.Path, item: Entry) -> str | None:
    ref = f"refs/heads/{item['branch']}"
    try:
        if lane_records.git(tree, "ls-remote", "--refs", "origin", ref):
            lane_records.git(tree, "push", "--no-verify", f"--force-with-lease={ref}:{item['head']}", "origin", f":{ref}")
    except (ValueError, subprocess.SubprocessError) as error:
        return f"一時ブランチ{item['branch']}を消せない: {error}"
    return None


def advance_checkout(tree: pathlib.Path, base_branch: str) -> str | None:
    try:
        with lane_records.target_locked({"common_dir": lane_records.common(tree)}, base_branch):
            return advance_checkout_locked(tree, base_branch)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"{tree}の{base_branch}を進められない（公開は済んでいる）: {error}"


def advance_checkout_locked(tree: pathlib.Path, base_branch: str) -> str | None:
    target = tree
    try:
        checkout = next((path for path, branch in lane_records.worktrees(tree).items() if branch == base_branch), None)
        if checkout is None:
            return None
        target = pathlib.Path(checkout)
        tip = _fetch_base(target, base_branch)
        if not lane_records.is_ancestor(target, tip, "HEAD"):
            lane_records.git(target, "merge", "--ff-only", tip)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"{target}の{base_branch}を進められない（公開は済んでいる）: {error}"
    return None


def _chosen(current: Queue, chosen: Sequence[str]) -> list[Entry]:
    known = {item["branch"]: item for item in current["entries"]}
    if not chosen or len(set(chosen)) != len(chosen):
        raise ValueError(Check.MISTAKE.explain("入れるブランチを重複なく1本以上指定する"))
    if missing := [branch for branch in chosen if branch not in known]:
        reasons = {item["branch"]: item["reason"] for item in (*current["unfit"], *current["waiting"])}
        raise ActionableError(
            Check.AUTHORITY.explain(
                "マージキューにないブランチは取り込まない: "
                + "、".join(f"{branch}（{reasons.get(branch, 'マージキューにない')}）" for branch in missing)
            ),
            next_action="マージキューの一覧を読み直し、入れられるブランチだけで候補を作り直す",
        )
    return [known[branch] for branch in chosen]


def _settle(tree: pathlib.Path, repository: str, base_branch: str, items: Sequence[Entry]) -> dict[str, typing.Any]:
    notes = locations.private_notes_root()
    integrated = _fetch_base(tree, base_branch)
    if outside := [item["branch"] for item in items if not lane_records.is_ancestor(tree, item["head"], integrated)]:
        raise ValueError(f"統合先に入っていないブランチがある: {'、'.join(outside)}")
    names = [name for item in items for name in item["wis"]]
    now = datetime.datetime.now().astimezone()
    with sync.local_save(False):
        if names:
            transition_entries(
                notes,
                action="adopt",
                filenames=names,
                now=now,
                note=f"検証に合格し、{base_branch}へ入った（{integrated[:10]}までに反映）。",
                actor_is_agent=True,
                target_repo=repository,
                local_worktree=tree,
            )
    return {"adopted": names}


def return_entry(tree: pathlib.Path, base_branch: str, *, branch: str, reason: str) -> dict[str, typing.Any]:
    """戻した変更は次のレーンが同じブランチから続けるため、ブランチは消さない。 pyfltr: allow-comment(判断の理由)"""
    if not reason.strip():
        raise ValueError(Check.MISTAKE.explain("戻す理由を書く"))
    _require_publisher(_repository(tree))
    current = queue(tree, base_branch)
    heads = {item["branch"]: item for item in current["entries"]}
    if (entry := heads.get(branch)) is not None and entry["landed"]:
        raise ValueError(Check.AUTHORITY.explain(f"{branch}は統合先に入っている。戻さず、landで採用を終える"))
    found: dict[str, list[str]] = {item["branch"]: item["wis"] for item in (*current["entries"], *current["unfit"])}
    if branch not in found:
        raise ValueError(Check.MISTAKE.explain(f"マージキューにないブランチは戻せない: {branch}"))
    now = datetime.datetime.now().astimezone()
    stamp = display_time.format_display_time_with_offset(now.replace(microsecond=0))
    wis = found[branch]
    together = f"同じブランチのWI（1人の担当がまとめて直す）: {'、'.join(wis)}\n" if len(wis) > 1 else ""

    def update(data: dict[str, object], body: str) -> tuple[dict[str, object], str]:
        section = (
            f"{_RETURN_HEADING}（{stamp}）\n\n{reason.strip()}\n\n"
            f"{_CONTINUED.format(branch=branch)}（`origin`に残してある。このブランチから直し、レビューと検証を受けて渡し直す）\n"
            f"{together}"
        )
        # ユーザーコメントは本文の最後の節でなければ読めない。 pyfltr: allow-comment(外部制約)
        before, comment = user_comment.split_before_user_comment(body)
        updated = {**rework.returned(data, now), WI_PRIORITY_KEY: "high"}
        returned = f"{before.rstrip()}\n\n{section}{comment and f'\n{comment}'}"
        if comment and not user_comment.keeps_user_comment(body, returned):
            raise ActionableError(
                "戻す理由のコードブロックが閉じていないため、保存するとユーザーコメントが読めなくなる。何も変えていない",
                next_action="開始の行（```か~~~）だけがあるコードブロックを理由の中で閉じて再実行する",
            )
        return updated, returned

    with sync.local_save(False):
        _edit(wis, f"chore: {len(wis)}件をマージキューから担当へ戻す", update, branch=branch)
    return {"returned": wis, "returns": (entry["returns"] if entry else 0) + 1}


def _edit(
    names: Sequence[str],
    subject: str,
    update: typing.Callable[[dict[str, object], str], tuple[dict[str, object], str]],
    *,
    branch: str,
) -> None:
    notes = locations.private_notes_root()
    with sync.DEFAULT_STORAGE.mutation(notes, push_pending=True) as mutation:
        updated: dict[pathlib.Path, str] = {}
        for name in names:
            path = entries.entry_path(notes, name)
            data, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
            if data.get("state") != WI_STATE_INBOX or data.get("merge_branch") != branch:
                raise ActionableError(f"{name}の状態かブランチが変わった", next_action="マージキューの一覧を読み直してやり直す")
            data, body = update(dict(data), body)
            for key in WI_MERGE_KEYS:
                data.pop(key, None)
            updated[path] = frontmatter.serialize_frontmatter(data, body)
        # 途中の1件で止まっても一部だけを書き換えないよう、全件を確かめてから書く。 pyfltr: allow-comment(判断の理由)
        for path, text in updated.items():
            frontmatter.write_entry_text(path, text)
        mutation.commit(subject, [str(path.relative_to(notes)) for path in updated])


def was_returned(text: str, branch: str, head: str) -> bool:
    returned = max(text.rfind(line.format(branch=branch)) for line in (_CONTINUED, _CONTINUED_BEFORE_RENAME))
    return returned > max((m.start() for m in _HEAD_LINE.finditer(text) if m[1] == head), default=-1)
