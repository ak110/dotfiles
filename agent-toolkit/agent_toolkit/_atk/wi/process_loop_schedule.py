"""巡回の起動コマンドが判定する「次にやること」と、その配送・点検担当の起動。

統括（巡回の会話）が時機を自分で測らないよう、前景の起動コマンドが60秒ごとに観測して項目を求め、
状態ファイルへ保存する。統括へは起動入力、PostToolUseの制御通知、待機コマンドの3経路で、
同じ項目を会話ごとに1回だけ届ける。

状態ファイルは状態ディレクトリの`process-loop-schedule.json`の1つで、配送済みの識別子は
直近の統括の会話3つ分だけ保つ。開始時のWI集合は同じディレクトリの1ファイルを区間ごとに置き換える。  pyfltr: allow-comment
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterable, Mapping
from typing import Any

from filelock import FileLock

from agent_toolkit._atk import config_repositories
from agent_toolkit._atk.wi import process_loop_log, process_loop_release
from agent_toolkit._common import display_time, process_loop_session, process_tree
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.delegated_session import current_conversation_session_id, is_delegated
from agent_toolkit._common.runtime_environment import environment
lazy from agent_toolkit._common.progress_service_load import claim_service_load_notice

ROTATE_SECONDS = 10800
"""前の区切り（統括の会話の開始）から区切りの時機を知らせるまでの秒数。  pyfltr: allow-comment"""
ROTATE_LIMIT_SECONDS = 72000
"""統括の会話の稼働がこの秒数に達したら、区切りの時機を改めて知らせる。  pyfltr: allow-comment"""
PUBLISH_COUNT = 10
PUBLISH_SECONDS = 9000
"""未公開の統合の汎用の期限（件数と、最古の未公開commitからの秒数）。  pyfltr: allow-comment"""
INSPECTION_INTERVAL_SECONDS = 1800
EVALUATE_INTERVAL_SECONDS = 60
VERSION_INTERVAL_SECONDS = 600
"""公開バージョンと稼働バージョンの照合は子プロセスと接続を伴うため、判定の周期より長い間隔で行う。  pyfltr: allow-comment"""
PAYG_PROBE_INTERVAL_SECONDS = 300
"""上限の接近中も、従量課金の可用性を確かめるリクエストは短い間隔で繰り返さない。  pyfltr: allow-comment"""
RENDER_LIMIT = 3000
HEADING = "起動コマンドが判定した次にやること:"
WAIT_TIMEOUT_SECONDS = 1800
WAIT_TIMEOUT_EXIT = 3

_DELIVERED_SESSIONS = 3
_LAUNCH_KEY = "launch_delivered"
_WI_LINE = re.compile(r"^WI:\s*(\S+)", re.MULTILINE)
_POLL_SECONDS = 2.0
_LOG_MAX_BYTES = 1_000_000

_inspection: subprocess.Popen[bytes] | None = None
_alert_checks: dict[str, subprocess.Popen[bytes]] = {}


@dataclasses.dataclass(frozen=True)
class Item:
    id: str
    kind: str
    target: str
    text: str


@dataclasses.dataclass(frozen=True)
class IntegrationCheckout:
    worktree: pathlib.Path
    branch: str
    selection: pathlib.Path


@dataclasses.dataclass(frozen=True)
class PublicationCandidate:
    checkout: IntegrationCheckout
    head: str
    upstream: str
    upstream_head: str
    diverged: bool


@dataclasses.dataclass(frozen=True)
class RepositoryObservation:
    target: str
    unpublished_wis: int = 0
    oldest_unpublished: str | None = None
    oldest_unpublished_at: float | None = None
    unreleased_at: float | None = None
    """既定ブランチと異なる系統ブランチの、既定ブランチへ未反映のcommit（mergeを除く）の最古の時刻。  pyfltr: allow-comment"""
    unreleased_urgent: tuple[str, ...] = ()
    """既定ブランチへ未反映のcommitが記す、優先区分がurgentのWI。  pyfltr: allow-comment"""
    unpublished_urgent: tuple[str, ...] = ()
    unpublished_release: str | None = None
    """統合先へ取り込んだが系統ブランチへ未公開の、既定ブランチのcommit（リリースの取り込み）。  pyfltr: allow-comment"""
    publication: PublicationCandidate | None = None
    publication_problem: str | None = None


@dataclasses.dataclass(frozen=True)
class Context:
    segment_started_at: float
    supports_rotation: bool
    repositories: tuple[RepositoryObservation, ...] = ()
    version_mismatches: tuple[str, ...] = ()
    new_work: tuple[tuple[str, str], ...] = ()
    """未通知の新着の、通知の識別子（`<種類>:<ファイル名>`）と本文の1行。  pyfltr: allow-comment"""
    merges: tuple[tuple[str, str], ...] = ()
    """取り込み前のマージ用AWIの（ファイル名、対象）。開始時の集合に含まれていても毎回示す。  pyfltr: allow-comment"""


def _elapsed(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    return f"{minutes // 60}時間{minutes % 60}分" if minutes >= 60 else f"{minutes}分"


def evaluate(now: float, context: Context) -> list[Item]:
    """観測から次にやることを求める。時計と観測を引数で受け取り、外部の状態を読まない。  pyfltr: allow-comment"""
    items: list[Item] = []
    start = context.segment_started_at
    elapsed = now - start
    segment = int(start)
    if context.supports_rotation:
        tail = "担当への指示の送信やWIの状態変更を終えたら、process-wi all-repos の『統括の交代』で交代する"
        if elapsed >= ROTATE_SECONDS:
            items.append(Item(f"rotate:{segment}:3h", "rotate", "", f"区切りの時機（前の区切りから3時間）。{tail}"))
        if elapsed >= ROTATE_LIMIT_SECONDS:
            items.append(
                Item(f"rotate:{segment}:20h", "rotate", "", f"区切りの時機（統括の会話の稼働が20時間に達した）。{tail}")
            )
    for repo in context.repositories:
        if problem := repo.publication_problem:
            items.append(
                Item(
                    f"publication_check:{repo.target}",
                    "publication_check",
                    repo.target,
                    f"公開状況は未確認（{repo.target}）: {problem}。巡回の選定原本と公開先の設定を確認し、公開観測を取り直す。",
                )
            )
        elif (repo.unpublished_wis >= 1 or repo.unpublished_release) and repo.oldest_unpublished_at is not None:
            due = (
                repo.unpublished_release is not None
                or repo.unpublished_wis >= PUBLISH_COUNT
                or now - repo.oldest_unpublished_at >= PUBLISH_SECONDS
            )
            urgent = "、".join(repo.unpublished_urgent)
            priority_check = (
                f" 優先区分が残るWI: {urgent}。期限前の公開の判断には、WI本文で優先の根拠と解除条件を確認する。"
                if urgent
                else ""
            )
            identity = f":urgent:{hashlib.sha256(urgent.encode()).hexdigest()[:16]}" if urgent else ""
            source = ""
            action = " 期限に達したか、対象のプロジェクト規範が即時の公開を定める場合は公開担当を起動する。"
            if repo.unpublished_release:
                identity += f":release:{repo.unpublished_release}"
                action = f" リリースの取り込み（{repo.unpublished_release}）を含むため、期限を待たず公開担当を起動する。"
            if candidate := repo.publication:
                source = (
                    f" 統合先 {candidate.checkout.worktree} の {candidate.checkout.branch} ({candidate.head})、"
                    f"公開先 {candidate.upstream} ({candidate.upstream_head})。"
                )
                if candidate.diverged:
                    identity += ":diverged"
                    action = " 履歴が分岐している。公開条件を満たす時は先にレーン担当へ公開先の取り込みと検証を割り当てる。"
            items.append(
                Item(
                    f"publish:{repo.target}:{repo.oldest_unpublished}:{int(due)}{identity}",
                    "publish",
                    repo.target,
                    f"公開（{repo.target}）: 未公開の統合{repo.unpublished_wis}件、最古の未公開commit "
                    f"{display_time.format_display_time(repo.oldest_unpublished_at)}"
                    f"（{_elapsed(now - repo.oldest_unpublished_at)}経過）。"
                    f"汎用の期限（10件か最初の未公開commitから2時間30分）に{'達した' if due else '未達'}。"
                    + action
                    + priority_check
                    + source,
                )
            )
        if repo.unreleased_at is None:
            continue
        oldest = (
            f"既定ブランチへ未反映の最古commit {display_time.format_display_time(repo.unreleased_at)}"
            f"（{_elapsed(now - repo.unreleased_at)}経過）。"
        )
        items.extend(
            Item(identifier, "release_check", repo.target, text)
            for identifier, text in process_loop_release.release_notices(
                now, repo.target, repo.unreleased_at, repo.unreleased_urgent, oldest
            )
        )
    for message in context.version_mismatches:
        digest = hashlib.sha256(message.encode()).hexdigest()[:16]
        items.append(
            Item(f"version:{digest}", "version_mismatch", "", f"バージョンの不一致: {message}。更新・再起動の要否を判定する")
        )
    merge_names = {name for name, _target in context.merges}
    items.extend(
        Item(f"new_work:{key}", "new_work", "", f"{line}。選定へ加えるかを判断する")
        for key, line in context.new_work
        if key.partition(":")[2] not in merge_names
    )
    merge_bucket = max(0, int(elapsed // INSPECTION_INTERVAL_SECONDS))
    items.extend(
        Item(
            f"merge:{name}:{segment}:{merge_bucket}",
            "merge",
            target,
            f"取り込み前のマージ用AWI {name}（{target}）: 統合だけで成果が届く。"
            "レーンの空き待ち・レーン数の上限・新しい割当の一時停止の対象外。"
            "同じ作業資源を使う候補とは通常の着手順を適用する。",
        )
        for name, target in context.merges
    )
    return items


def state_path() -> pathlib.Path:
    return process_loop_session.control_root() / "process-loop-schedule.json"


def _baseline_path() -> pathlib.Path:
    return process_loop_session.control_root() / "process-loop-schedule-baseline.json"


def _read() -> dict[str, Any]:
    try:
        value = json.loads(state_path().read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return {}
    return value if isinstance(value, dict) and value.get("version") == 1 else {}


@contextlib.contextmanager
def _locked(timeout: float = 10) -> Generator[dict[str, Any]]:
    """状態を排他して読み、ブロックの終了時に書き戻す。  pyfltr: allow-comment"""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path.with_suffix(".lock"), timeout=timeout):
        state = _read() or {"version": 1}
        before = json.dumps(state, sort_keys=True)
        yield state
        if json.dumps(state, sort_keys=True) != before:
            atomic_write(path, json.dumps(state, ensure_ascii=False))


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _integration_checkout(value: object) -> IntegrationCheckout | None:
    data = _dict(value)
    worktree, branch, selection = (data.get(key) for key in ("worktree", "branch", "selection"))
    if not isinstance(worktree, str) or not isinstance(branch, str) or not isinstance(selection, str):
        return None
    path, selection_path = pathlib.Path(worktree), pathlib.Path(selection)
    if path.is_absolute() and branch and selection_path.is_absolute():
        return IntegrationCheckout(path, branch, selection_path)
    return None


def inspection_evidence() -> tuple[dict[str, pathlib.Path], list[Item]]:
    state = _read()
    selections = {
        key: checkout.selection
        for key, entry in _dict(state.get("integration_checkouts")).items()
        if (checkout := _integration_checkout(entry)) is not None
    }
    return selections, [item for item in _items(state) if item.kind in {"publish", "publication_check"}]


def record_integration_checkout(worktree: pathlib.Path, branch: str, selection: pathlib.Path) -> None:
    environ = environment()
    session = current_conversation_session_id(environ)
    if session is None or orchestrator_session_id(environ) != session:
        return
    location = config_repositories.git_storage(worktree)
    if location is None:
        return
    matches = [repo for repo in _configured_repositories() if repo.common_dir == location.common_dir]
    if len(matches) > 1:
        # 追跡refを解決できない間も、branchの設定に識別情報が残る。  pyfltr: allow-comment
        remote = _git(worktree, "config", "--get", f"branch.{branch}.remote")
        merge = _git(worktree, "config", "--get", f"branch.{branch}.merge")
        matches = [
            repo for repo in matches if remote == "origin" and (public := _branch(repo)) and merge == f"refs/heads/{public}"
        ]
    if len(matches) != 1:
        return
    with _locked() as state:
        if isinstance(_dict(state.get("segment")).get("started_at"), (int, float)):
            checkouts = _dict(state.get("integration_checkouts"))
            checkouts[matches[0].key] = {"worktree": str(worktree), "branch": branch, "selection": str(selection.resolve())}
            state["integration_checkouts"] = checkouts


def _items(state: Mapping[str, Any]) -> list[Item]:
    result = []
    switch = state.get("connection_switch")
    if isinstance(switch, dict):
        result.append(Item(str(switch["id"]), "rotate", "", str(switch["text"])))
    for raw in state.get("items", ()):
        if isinstance(raw, dict):
            try:
                result.append(Item(str(raw["id"]), str(raw["kind"]), str(raw["target"]), str(raw["text"])))
            except KeyError:
                continue
    return result


def segment_started_at() -> float | None:
    value = _dict(_read().get("segment")).get("started_at")
    return float(value) if isinstance(value, (int, float)) else None


def claim_payg_probe(segment: float, now: float) -> bool:
    with _locked() as state:
        if _dict(state.get("segment")).get("started_at") != segment or state.get("connection_switch"):
            return False
        last = state.get("last_payg_probe")
        if isinstance(last, (int, float)) and 0 <= now - last < PAYG_PROBE_INTERVAL_SECONDS:
            return False
        state["last_payg_probe"] = now
    return True


def record_connection_switch(segment: float, reason: str) -> bool:
    with _locked() as state:
        if _dict(state.get("segment")).get("started_at") != segment:
            return False
        if reason not in {"imminent", "reached", "payg_budget"}:
            state.pop("connection_switch", None)
            return False
        if state.get("connection_switch"):
            return False
        description = (
            "従量課金の週予算は無効または上限に到達した"
            if reason == "payg_budget"
            else "サブスク枠は次の作業の区切りまでに尽きる見込みか、既に上限に達した"
        )
        state["connection_switch"] = {
            "id": f"rotate:{segment}:claude-connection",
            "text": (
                f"Claude統括の接続を見直す: {description}。"
                "進行中の原子的な操作を終えたら、新たな作業は始めず「統括の交代」の手順を行う"
            ),
        }
    return True


def _delivered(state: Mapping[str, Any], session_id: str | None) -> set[str]:
    segment = _dict(state.get("segment"))
    delivered = set(segment.get(_LAUNCH_KEY, ()))
    sessions = _dict(state.get("delivered"))
    if session_id is not None:
        delivered.update(sessions.get(session_id, ()))
    return delivered


def pending(session_id: str) -> list[Item]:
    state = _read()
    delivered = _delivered(state, session_id)
    return [item for item in _items(state) if item.id not in delivered]


def mark_delivered(session_id: str, ids: Iterable[str]) -> None:
    identifiers = list(ids)
    if not identifiers:
        return
    with _locked() as state:
        _record_delivered(state, session_id, identifiers)


def _record_delivered(state: dict[str, Any], session_id: str, identifiers: list[str]) -> None:
    sessions = _dict(state.get("delivered"))
    known = [value for value in sessions.pop(session_id, ()) if isinstance(value, str)]
    sessions[session_id] = sorted({*known, *identifiers})
    while len(sessions) > _DELIVERED_SESSIONS:
        sessions.pop(next(iter(sessions)))
    state["delivered"] = sessions


def _fit(items: list[Item]) -> tuple[list[Item], int]:
    shown: list[Item] = []
    size = len(HEADING)
    for item in items:
        line = f"\n- {item.text}"
        reserve = len("\n- ほか999件は次の配送で示す")
        if size + len(line) + reserve > RENDER_LIMIT and shown:
            break
        shown.append(item)
        size += len(line)
    return shown, len(items) - len(shown)


def render(items: list[Item]) -> str:
    """見出しと項目ごとの行を3000文字以内で返す。収まらない項目は件数だけ示す。  pyfltr: allow-comment"""
    if not items:
        return ""
    shown, rest = _fit(items)
    lines = [HEADING, *(f"- {item.text}" for item in shown)]
    if rest:
        lines.append(f"- ほか{rest}件は次の配送で示す")
    return "\n".join(lines)[:RENDER_LIMIT]


def take_for_launch() -> str:
    """起動入力へ足す本文を返し、その区間の起動で配送済みにする。状態が無ければ空文字列を返す。  pyfltr: allow-comment"""
    try:
        with _locked() as state:
            delivered = _delivered(state, None)
            items = [item for item in _items(state) if item.id not in delivered]
            shown, _ = _fit(items)
            if not shown:
                return ""
            segment = state.setdefault("segment", {})
            segment[_LAUNCH_KEY] = sorted({*segment.get(_LAUNCH_KEY, ()), *(item.id for item in shown)})
            return render(items)
    except (OSError, ValueError) as error:
        process_loop_log.append("schedule_launch_failed", error=type(error).__name__, detail=str(error))
        return ""


def take_signal(session_id: str, *, instructions: bool = True, lock_timeout: float = 10) -> str | None:
    """未配送の項目と（指定時は）追加指示を本文にし、配送済み・消費済みにする。無ければNone。  pyfltr: allow-comment"""
    parts: list[str] = []
    with _locked(timeout=lock_timeout) as state:
        delivered = _delivered(state, session_id)
        items = [item for item in _items(state) if item.id not in delivered]
        shown, _ = _fit(items)
        if shown:
            _record_delivered(state, session_id, [item.id for item in shown])
            parts.append(render(items))
    if instructions and process_loop_log.has_instructions():
        with process_loop_log.launch_instructions(timeout=lock_timeout) as body:
            pass
        if body:
            parts.append("process-loopへの追加指示:\n" + body)
    return "\n\n".join(parts) if parts else None


def delivered_new_work(session_id: str) -> set[str]:
    """統括へ配送済みの新着の通知の識別子（`<種類>:<ファイル名>`）を返す。  pyfltr: allow-comment"""
    prefix = "new_work:"
    return {value.removeprefix(prefix) for value in _delivered(_read(), session_id) if value.startswith(prefix)}


def has_signal(session_id: str) -> bool:
    return bool(pending(session_id)) or bool(process_loop_log.read_instructions())


def orchestrator_session_id(environ: Mapping[str, str]) -> str | None:
    """呼び出した会話が識別済みの常駐の統括（委譲先・--onceでない）なら、その会話IDを返す。  pyfltr: allow-comment"""
    identifier = process_loop_session.identified_process_loop_session_id(environ)
    if identifier is None or is_delegated(environ) or environ.get(process_loop_session.ONCE_ENV) == "1":
        return None
    current = current_conversation_session_id(environ)
    return identifier if current in (None, identifier) else None


# --- 起動コマンドの観測 ---  # pyfltr: allow-comment


def _git(repo: pathlib.Path, *args: str) -> str | None:
    from agent_toolkit._git import command  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return command.optional_output(list(args), repo, timeout=30)


def _branch(repo: Any) -> str | None:
    if repo.branch is not None:
        return str(repo.branch)
    current = _git(repo.worktree, "symbolic-ref", "--quiet", "--short", "HEAD")
    return current or None


def _urgent_wis(names: set[str], target: str) -> tuple[str, ...]:
    from agent_toolkit._atk.wi import layout, priority, uwi_scan  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.entry_text import parse_frontmatter  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    notes = uwi_scan.private_notes_root()
    if not names or notes is None:
        return ()
    result = []
    for name in sorted(names):
        path = layout.unique_dated_entry_path(notes, name)
        if path is None:
            continue
        try:
            parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError:
            continue
        if parsed is not None:
            metadata, _ = parsed
            if metadata.get("target_repo") == target and priority.priority_of(metadata) == priority.URGENT:
                result.append(name)
    return tuple(result)


def _publication_candidate(
    checkout: IntegrationCheckout, common_dir: pathlib.Path, upstream: str, upstream_head: str
) -> tuple[PublicationCandidate | None, str | None]:
    storage = config_repositories.git_storage(checkout.worktree)
    if storage is None or storage.common_dir != common_dir:
        return None, "登録したworktreeを対象リポジトリのworktreeとして確認できない"
    ref = f"refs/heads/{checkout.branch}"
    if _git(checkout.worktree, "symbolic-ref", "--quiet", "HEAD") != ref:
        return None, "登録したブランチをcheckoutしていないか、checkoutを照会できない"
    if _git(checkout.worktree, "rev-parse", "--symbolic-full-name", "@{upstream}") != upstream:
        return None, f"追跡先が{upstream}と一致しないか、追跡先を照会できない"
    head = _git(checkout.worktree, "rev-parse", "--verify", ref)
    if head is None:
        return None, "登録したブランチのHEADを取得できない"
    comparison = _git(checkout.worktree, "rev-list", "--left-right", "--count", f"{upstream_head}...{head}")
    if comparison is None:
        return None, "公開元と公開先の履歴を比較できない"
    behind, ahead = map(int, comparison.split())
    if not ahead:
        return None, None
    return PublicationCandidate(checkout, head, upstream, upstream_head, bool(behind)), None


def observe_repository(repo: Any, checkout: IntegrationCheckout | None = None) -> RepositoryObservation:
    """登録対象の系統ブランチの未公開の統合と、既定ブランチへの未反映を観測する。  pyfltr: allow-comment"""
    branch = _branch(repo)
    if branch is None:
        return RepositoryObservation(repo.key, publication_problem=f"{repo.worktree} の公開系統を特定できない")
    upstream = f"origin/{branch}"
    upstream_ref = f"refs/remotes/{upstream}"
    upstream_head = _git(repo.worktree, "rev-parse", "--verify", "--quiet", upstream_ref)
    if upstream_head is None:
        return RepositoryObservation(repo.key, publication_problem=f"{repo.worktree} の {upstream_ref} を取得できない")
    candidate, problem = None, None
    if checkout is not None:
        candidate, problem = _publication_candidate(checkout, repo.common_dir, upstream_ref, upstream_head)
        if problem:
            problem = f"{checkout.worktree} の {checkout.branch}: {problem}"
    head = candidate.head if candidate else f"refs/heads/{branch}" if checkout is None else None
    unpublished = ""
    if head:
        history = _git(repo.worktree, "log", "--reverse", "--format=%H%x00%ct%x00%B%x1e", f"{upstream_head}..{head}")
        if history is None:
            source = checkout.worktree if checkout is not None else repo.worktree
            problem = f"{source} の公開元 {head} から公開先 {upstream_ref} までの履歴を取得できない"
            candidate = None
        else:
            unpublished = history
    names: set[str] = set()
    oldest: tuple[str, float] | None = None
    for record in unpublished.split("\x1e"):
        fields = record.strip("\n").split("\x00", 2)
        if len(fields) != 3:
            continue
        oid, stamp, body = fields
        found = set(_WI_LINE.findall(body))
        if found and oldest is None:
            oldest = oid, float(stamp)
        names |= found
    unreleased_at, unreleased_wis, unpublished_release = None, set(), None
    default = _git(repo.worktree, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if default and default != upstream and head and unpublished:
        # 取り込んだリリースの採番は、WIを記すcommitが無くても系統ブランチを追跡する環境へ届ける。  pyfltr: allow-comment
        released = _git(repo.worktree, "merge-base", head, f"refs/remotes/{default}")
        if released and _git(repo.worktree, "merge-base", "--is-ancestor", released, upstream_head) is None:
            unpublished_release = released
            if oldest is None:
                stamp = _git(repo.worktree, "log", "-1", "--format=%ct", released)
                oldest = (released, float(stamp)) if stamp else None
    if default and default != upstream:
        # リリースを開発branchへ戻すmergeは公開済みの内容だけを運ぶため、未反映に数えない。  pyfltr: allow-comment
        unreleased = _git(
            repo.worktree, "log", "--reverse", "--no-merges", "--format=%ct%x00%B%x1e", f"{default}..{upstream_head}"
        )
        records = [record.strip("\n").split("\x00", 1) for record in (unreleased or "").split("\x1e")]
        stamps = [fields for fields in records if len(fields) == 2]
        if stamps:
            unreleased_at = float(stamps[0][0])
            unreleased_wis = {name for _, body in stamps for name in _WI_LINE.findall(body)}
    return RepositoryObservation(
        repo.key,
        len(names),
        oldest[0] if oldest else None,
        oldest[1] if oldest else None,
        unreleased_at,
        _urgent_wis(unreleased_wis, repo.key.partition("@")[0]),
        _urgent_wis(names, repo.key.partition("@")[0]),
        unpublished_release,
        candidate,
        problem,
    )


def _atk_command(*arguments: str) -> list[str]:
    root = pathlib.Path(__file__).resolve().parents[3]
    return [sys.executable, str(root / "agent_toolkit" / "atk.py"), *arguments]


def _child_environment() -> dict[str, str]:
    from agent_toolkit._atk.wi import process_loop_env  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common import plugin_environment  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    root = pathlib.Path(__file__).resolve().parents[3]
    return plugin_environment.direct_environment(root, process_loop_env.compaction_env(process_loop_env.child_env()))


def observe_service_versions() -> tuple[str, ...]:
    try:
        result = process_tree.run_with_timeout(
            _atk_command("serve", "versions"),
            env=_child_environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return ()
    return tuple(
        line.strip()
        for line in result.stdout.splitlines()
        if line.startswith(("atk serve:", "agents_server:")) and ("不一致" in line or "バージョンを取得できません" in line)
    )


def host_version(engine: str) -> str | None:
    executable = shutil.which(engine)
    if executable is None:
        return None
    try:
        result = process_tree.run_with_timeout(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    first = result.stdout.strip().splitlines()[:1]
    return first[0] if result.returncode == 0 and first else None


def _record_baseline() -> dict[str, Any]:
    from agent_toolkit._atk import config  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import entries, snapshot, uwi_scan  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.constants import WI_STATES, WI_TYPE_UWI  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    notes = uwi_scan.private_notes_root()
    if notes is None:
        return {}
    rows = tuple(entries.iter_entries(notes, WI_STATES, None))
    path = _baseline_path()
    digest = snapshot.save(path, rows)
    unanswered = sorted(
        snapshot.identifiers(row for row in rows if row[4] == WI_TYPE_UWI and uwi_scan.answer_label(row[2]) == "unanswered")
    )
    return {
        json.dumps([repo.repo_id, repo.branch]): {
            "repo": repo.repo_id,
            "branch": repo.branch,
            "path": str(path),
            "notes": str(notes.resolve()),
            "digest": digest,
            "unanswered": unanswered,
        }
        for repo in config.resolve_configured_repositories()
    }


def _reconcile_leases(now: float) -> None:
    """巡回の稼働中、巡回内で着手したリースを延長し、所有者の消えたリースを解放する。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi import lease, uwi_scan  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    notes = uwi_scan.private_notes_root()
    if notes is not None:
        lease.reconcile(
            notes, now=datetime.datetime.fromtimestamp(now, datetime.UTC), observer=lease.observer(process_loop=True)
        )


def _observe_new_work(state: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    from agent_toolkit._atk.wi import background_sync, queue_changes, uwi_scan, wait  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    segment = _dict(state.get("segment"))
    sources = segment.get("baseline")
    notes = uwi_scan.private_notes_root()
    if not isinstance(sources, dict) or not sources or notes is None:
        return ()
    background_sync.schedule(notes)
    stamp = wait.index_stamp(wait.index_path(notes))
    previous = _dict(state.get("new_work"))
    if stamp is not None and stamp == previous.get("stamp") and previous.get("segment") == segment.get("started_at"):
        return tuple((str(key), str(line)) for key, line in previous.get("items", ()))
    # 投入元の会話を持つ回答は投入元へ届くため、統括の項目にしない。  # pyfltr: allow-comment
    result, _answers = queue_changes.scan(notes, sources, set())
    found = tuple(sorted(result.items()))
    state["new_work"] = {"stamp": stamp, "segment": segment.get("started_at"), "items": [list(entry) for entry in found]}
    return found


def _observe_merges(state: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """巡回の対象のinboxにある、`source: implement`で`merge_branch`を持つAWIを返す。

    キューが変わらなければ前回の結果を使う。  pyfltr: allow-comment
    """
    from agent_toolkit._atk.wi import entries, uwi_scan, wait  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_TYPE_AWI  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.entry_text import parse_frontmatter  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.formatters import parse_source  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    notes = uwi_scan.private_notes_root()
    targets = sorted({repo.repo_id for repo in _configured_repositories()})
    if notes is None or not targets:
        return ()
    stamp = wait.index_stamp(wait.index_path(notes))
    previous = _dict(state.get("merges"))
    if stamp is not None and stamp == previous.get("stamp") and previous.get("targets") == targets:
        return tuple((str(name), str(target)) for name, target in previous.get("items", ()))
    found = sorted(
        {
            (path.name, repo)
            for path, repo, body, _state, kind in entries.iter_entries(
                notes, (WI_STATE_INBOX,), targets, WI_TYPE_AWI, indexed=True
            )
            if kind == WI_TYPE_AWI
            and parse_source(body) == "implement"
            and (parse_frontmatter(body) or ({}, ""))[0].get("merge_branch")
        }
    )
    state["merges"] = {"stamp": stamp, "targets": targets, "items": [list(entry) for entry in found]}
    return tuple(found)


def _configured_repositories() -> tuple[Any, ...]:
    from agent_toolkit._atk import config  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return config.resolve_configured_repositories()


def begin_segment(now: float, *, supports_rotation: bool, engine: str, preserve_integrations: bool = False) -> None:
    """開始時のWI集合を固定し、外部照会は統括起動後の定期処理へ渡す。  pyfltr: allow-comment"""
    try:
        baseline = _record_baseline()
    except Exception as error:  # noqa: BLE001  # 開始時集合を記録できなくても巡回は止めない
        process_loop_log.append("schedule_baseline_failed", error=type(error).__name__, detail=str(error))
        baseline = {}
    with _locked() as state:
        if not preserve_integrations:
            state.pop("integration_checkouts", None)
        state["segment"] = {
            "started_at": now,
            "supports_rotation": supports_rotation,
            "engine": engine,
            "baseline": baseline,
            _LAUNCH_KEY: [],
        }
        state.pop("items", None)
        state.pop("versions", None)
        state.pop("connection_switch", None)


def refresh(
    now: float,
    *,
    observe_versions: Callable[[], tuple[str, ...]] | None = None,
    expected_segment: float | None = None,
) -> list[Item]:
    """観測して判定し、結果を状態ファイルへ保存する。観測ごとの失敗はログへ残して残りを続ける。  pyfltr: allow-comment"""
    state = _read()
    segment = _dict(state.get("segment"))
    if not isinstance(segment.get("started_at"), (int, float)):
        return []
    if expected_segment is not None and segment["started_at"] != expected_segment:
        return []
    repositories: list[RepositoryObservation] = []
    checkouts = _dict(state.get("integration_checkouts"))
    try:
        for repo in _configured_repositories():
            try:
                checkout = _integration_checkout(checkouts.get(repo.key))
                repositories.append(observe_repository(repo, checkout) if checkout is not None else observe_repository(repo))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                process_loop_log.append("schedule_repository_failed", target=repo.key, error=type(error).__name__)
                problem = f"{repo.worktree} の公開観測に失敗した（{type(error).__name__}）"
                repositories.append(RepositoryObservation(repo.key, publication_problem=problem))
    except (OSError, ValueError) as error:
        process_loop_log.append("schedule_repository_failed", error=type(error).__name__, detail=str(error))
    versions = _dict(state.get("versions"))
    checked_at = versions.get("checked_at")
    mismatches = tuple(str(value) for value in versions.get("mismatches", ()))
    host = versions.get("host")
    starting_host_version = segment.get("host_version")
    if not isinstance(checked_at, (int, float)) or now - checked_at >= VERSION_INTERVAL_SECONDS:
        mismatches = (observe_service_versions if observe_versions is None else observe_versions)()
        engine = str(segment.get("engine") or "")
        current = host_version(engine) if engine else None
        recorded = starting_host_version
        if recorded is None:
            starting_host_version = current
        host = (
            f"ホスト本体（{engine}）の導入済みのバージョンが統括の起動時と異なる（起動時: {recorded}、現在: {current}）。"
            "次の区切りで更新後の配布物を使う会話へ交代する"
            if current is not None and recorded is not None and current != recorded
            else None
        )
        versions = {"checked_at": now, "mismatches": list(mismatches), "host": host}
    _reconcile_leases(now)
    try:
        new_work = _observe_new_work(state)
    except Exception as error:  # noqa: BLE001  # キューを走査できない回は前回の結果を使わず項目を出さない
        process_loop_log.append("schedule_new_work_failed", error=type(error).__name__, detail=str(error))
        new_work = ()
    try:
        merges = _observe_merges(state)
    except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # 走査できない回は項目を出さず、巡回の監視を止めない
        process_loop_log.append("schedule_merges_failed", error=type(error).__name__, detail=str(error))
        merges = ()
    context = Context(
        float(segment["started_at"]),
        bool(segment.get("supports_rotation")),
        tuple(repositories),
        (*mismatches, *((host,) if isinstance(host, str) else ())),
        new_work,
        merges,
    )
    items = evaluate(now, context)
    with _locked() as current_state:
        if _dict(current_state.get("segment")).get("started_at") != segment["started_at"]:
            return items
        current_state["items"] = [dataclasses.asdict(item) for item in items]
        current_state["evaluated_at"] = now
        current_state["versions"] = versions
        if starting_host_version is not None:
            current_state["segment"]["host_version"] = starting_host_version
        if "new_work" in state:
            current_state["new_work"] = state["new_work"]
        if "merges" in state:
            current_state["merges"] = state["merges"]
    return items


# --- 点検担当と振り返りの起動 ---  # pyfltr: allow-comment


def _spawn(arguments: list[str], cwd: pathlib.Path, log_name: str) -> subprocess.Popen[bytes]:
    from agent_toolkit._common import file_lock, windows_job  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    log_path = process_loop_session.control_root() / log_name
    log_path.parent.mkdir(parents=True, exist_ok=True)
    file_lock.rotate_if_needed(log_path, _LOG_MAX_BYTES)
    with log_path.open("ab") as log:
        child = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with  # 待機は呼び出し元ではなく回収スレッドが行う
            _atk_command(*arguments),
            cwd=cwd,
            env=_child_environment(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    threading.Thread(target=child.wait, name="process-loop-check-reaper", daemon=True).start()
    return child


def launch_inspection(cwd: pathlib.Path) -> bool:
    """30分点検の担当を背景で起動する。前回の点検が動いていれば起動しない。  pyfltr: allow-comment"""
    global _inspection  # noqa: PLW0603  # pylint: disable=global-statement  # 起動コマンドの寿命で前回の点検を追う
    if _inspection is not None and _inspection.poll() is None:
        process_loop_log.append("inspection_skipped", pid=_inspection.pid)
        return False
    try:
        _inspection = _spawn(
            ["run-skill", "--args", "inspect", "--work-dir", str(cwd), "agent-toolkit:process-loop"],
            cwd,
            "process-loop-inspection.log",
        )
    except OSError as error:
        process_loop_log.append("inspection_launch_failed", error=type(error).__name__, detail=str(error))
        return False
    process_loop_log.append("inspection_launched", pid=_inspection.pid)
    return True


def launch_alert_checks() -> int:
    """巡回の対象ごとにCI失敗とIssue・PRの定期確認を背景で起動し、起動した件数を返す。

    対象外の登録・確認間隔・`--no-alerts`は`atk wi check-alerts --periodic`が判定するため、ここでは絞らない。
    同じ対象の前回の確認が動いていれば重ねない。  pyfltr: allow-comment
    """
    try:
        repositories = _configured_repositories()
    except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # 設定の不備で巡回の監視を止めない
        process_loop_log.append("alert_check_skipped", error=type(error).__name__, detail=str(error))
        return 0
    launched = 0
    for worktree in dict.fromkeys(repo.worktree for repo in repositories):
        key = str(worktree)
        previous = _alert_checks.get(key)
        if previous is not None and previous.poll() is None:
            continue
        try:
            _alert_checks[key] = _spawn(
                ["wi", "check-alerts", "--periodic", "--target-repo", key], worktree, "process-loop-alerts.log"
            )
        except OSError as error:
            process_loop_log.append("alert_check_launch_failed", target=key, error=type(error).__name__, detail=str(error))
            continue
        launched += 1
    return launched


def launch_review_batch(cwd: pathlib.Path) -> bool:
    """交代の時点で前区間の振り返り（review-sessionのbatch）を背景で起動する。排他はbatchが持つ。  pyfltr: allow-comment"""
    try:
        process = _spawn(["run-skill", "--args", "batch", "agent-toolkit:review-session"], cwd, "process-loop-review.log")
    except OSError as error:
        process_loop_log.append("review_batch_launch_failed", error=type(error).__name__, detail=str(error))
        return False
    process_loop_log.append("review_batch_launched", pid=process.pid)
    return True


# --- 統括の待機 ---  # pyfltr: allow-comment


class _SignalSource:
    """統括の次にやることと追加指示を、委譲先の待機を終わらせる新着として渡す。  pyfltr: allow-comment"""

    def __init__(self, session_id: str, environ: Mapping[str, str]) -> None:
        self._session_id = session_id
        self._environ = environ

    def paths(self) -> set[pathlib.Path]:
        return {state_path(), process_loop_log.instruction_path()}

    def take(self) -> str | None:
        return take_signal(self._session_id) if has_signal(self._session_id) else None

    def at_deadline(self) -> str | None:
        return claim_service_load_notice(self._session_id, environ=self._environ) or None


def wait_for_signal(
    timeout: float,
    *,
    children_wait: Callable[[_SignalSource], int] | None = None,
    environ: Mapping[str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """統括の待機。配下の終了・通知、次にやること、追加指示のどれかが届くまで待つ。

    `children_wait`は配下の待機（`atk agents wait`）を、この信号でも終わる形で実行する。
    配下が無い（終了コード10）時は信号だけを待つ。
    通知があれば0、時間切れは3。  pyfltr: allow-comment
    """
    from agent_toolkit._atk import outcome  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    environment = os.environ if environ is None else environ
    session_id = orchestrator_session_id(environment)
    if session_id is None:
        outcome.report_failure(
            "巡回の統括の会話から実行されていない",
            next_action="委譲先や--onceの会話では使わず、子の結果は`atk agents wait`で待つ",
        )
        return 1
    if children_wait is not None:
        code = children_wait(_SignalSource(session_id, environment))
        if code != _NO_CHILDREN_EXIT:
            return code
    if not math.isfinite(timeout) or timeout < 0:
        timeout = WAIT_TIMEOUT_SECONDS
    deadline = clock() + min(timeout, WAIT_TIMEOUT_SECONDS)
    while True:
        if has_signal(session_id) and (body := take_signal(session_id)):
            print(body, flush=True)
            return 0
        remaining = deadline - clock()
        if remaining <= 0:
            if notice := claim_service_load_notice(session_id, environ=environment):
                print(notice.strip(), flush=True)
                return 0
            print(
                "配下の終了・通知、次にやること、追加指示は現れなかった。`atk wi process-loop wait`を再実行して待機を続ける。",
                file=sys.stderr,
            )
            return WAIT_TIMEOUT_EXIT
        sleep(min(_POLL_SECONDS, remaining))


_NO_CHILDREN_EXIT = 10
"""`atk agents wait`が待機対象の不在を示す終了コード。  pyfltr: allow-comment"""


def changed(previous: object) -> str | None:
    """状態ファイルの目印（inode・大きさ・更新時刻）が前回と異なれば新しい値を、同じか読めなければNoneを返す。

    置き換えの書き込みは同じ時刻の刻みに収まることがあるため、更新時刻だけでは比べない。  pyfltr: allow-comment
    """
    try:
        stat = os.stat(state_path())
    except OSError:
        return None
    current = f"{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"
    return None if current == previous else current
