"""常駐スケジューラーの観測。外部（WIキュー、Git、稼働中のサービス）を読むのはこのモジュールだけである。  pyfltr: allow-comment

登録リポジトリの観測（`observe_repository`）から、公開・公開の確認・リリースの確認・バージョンの不一致の通知を`evaluate`で求める。
新着とマージ用AWIは通知にせず、`machine`が`Observed`の差から起こす。
WIの所有はprocessingのリース（w3）の所有会話で、`read_queue`の1か所で読む。スケジューラーは観測ごとに`renew_leases`で
自分が着手したWIのリースを延ばし、止まれば延長が途絶えてリースの期限でWIが選定の対象へ戻る。
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import os
import pathlib
import re
import subprocess
import sys
import typing

from agent_toolkit._atk import config_repositories, config_settings, lane_integration_input, orchestrator
from agent_toolkit._atk.loop import children
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.wi import background_sync, entries, layout, lease, listing, priority, process_loop_release, uwi_scan
from agent_toolkit._atk.wi.constants import (
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.formatters import body_summary, parse_source
from agent_toolkit._atk.wi.priority import priority_of
from agent_toolkit._common import display_time, mcp_environment, plugin_environment, process_tree, usage_observation
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command as git_command
from agent_toolkit._git import release_content as _release_content

_ERRORS = (OSError, ValueError, ActionableError)
_ROOT = pathlib.Path(__file__).resolve().parents[3]
_WI_LINE = re.compile(r"^WI:\s*(\S+)", re.MULTILINE)

PUBLISH_COUNT = 10


PUBLISH_SECONDS = 9000
"""未公開の統合の汎用の期限（件数と、最古の未公開commitからの秒数）。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Notice:
    """登録リポジトリとサービスの観測から求めた通知。`_item`で状態機械の`Item`にする。  pyfltr: allow-comment"""

    id: str
    kind: str
    target: str
    text: str
    action: str | None = None
    """この通知で始める公開の種類（期限に達したpublishと便・緊急便）。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class IntegrationCheckout:
    worktree: pathlib.Path
    branch: str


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
    """系統ブランチに既定ブランチへ未反映の内容がある時の、未反映のcommitの最古の時刻。  pyfltr: allow-comment"""
    unreleased_urgent: tuple[str, ...] = ()
    """既定ブランチへ未反映のcommitが記す、優先区分がurgentのWI。  pyfltr: allow-comment"""
    unpublished_urgent: tuple[str, ...] = ()
    unpublished_release: str | None = None
    """統合先へ取り込んだが系統ブランチへ未公開の、既定ブランチのcommit（リリースの取り込み）。  pyfltr: allow-comment"""
    release: m.PublishGoal | None = None
    """未反映がある時の便・緊急便の目標（系統ブランチの観測した先端を候補に既定ブランチへ）。  pyfltr: allow-comment"""
    publication: PublicationCandidate | None = None
    publication_problem: str | None = None


def _elapsed(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    return f"{minutes // 60}時間{minutes % 60}分" if minutes >= 60 else f"{minutes}分"


def evaluate(
    now: float, repositories: typing.Iterable[RepositoryObservation], version_mismatches: typing.Iterable[str]
) -> list[Notice]:
    """観測から次にやることを求める。時計と観測を引数で受け取り、外部の状態を読まない。  pyfltr: allow-comment"""
    items: list[Notice] = []
    for repo in repositories:
        if problem := repo.publication_problem:
            items.append(
                Notice(
                    f"publication_check:{repo.target}:{hashlib.sha256(problem.encode()).hexdigest()[:16]}",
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
            action = " 期限に達したら公開担当を起動する。"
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
                Notice(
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
                    "publish" if due and not (candidate and candidate.diverged) else None,
                )
            )
        if repo.unreleased_at is None:
            continue
        oldest = (
            f"既定ブランチへ未反映の最古commit {display_time.format_display_time(repo.unreleased_at)}"
            f"（{_elapsed(now - repo.unreleased_at)}経過）。"
        )
        items.extend(
            Notice(identifier, "release_check", repo.target, text, action)
            for identifier, text, action in process_loop_release.release_notices(
                now, repo.target, repo.unreleased_at, repo.unreleased_urgent, oldest
            )
        )
    for message in version_mismatches:
        digest = hashlib.sha256(message.encode()).hexdigest()[:16]
        items.append(
            Notice(f"version:{digest}", "version_mismatch", "", f"バージョンの不一致: {message}。更新・再起動の要否を判定する")
        )
    return items


def run_git(repo: pathlib.Path, *args: str) -> str | None:
    return git_command.optional_output(list(args), repo, timeout=30)


def public_branch(repo: typing.Any) -> str | None:
    if repo.branch is not None:
        return str(repo.branch)
    current = run_git(repo.worktree, "symbolic-ref", "--quiet", "--short", "HEAD")
    return current or None


def urgent_wis(names: set[str], target: str) -> tuple[str, ...]:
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
    if run_git(checkout.worktree, "symbolic-ref", "--quiet", "HEAD") != ref:
        return None, "登録したブランチをcheckoutしていないか、checkoutを照会できない"
    if run_git(checkout.worktree, "rev-parse", "--symbolic-full-name", "@{upstream}") != upstream:
        return None, f"追跡先が{upstream}と一致しないか、追跡先を照会できない"
    head = run_git(checkout.worktree, "rev-parse", "--verify", ref)
    if head is None:
        return None, "登録したブランチのHEADを取得できない"
    comparison = run_git(checkout.worktree, "rev-list", "--left-right", "--count", f"{upstream_head}...{head}")
    if comparison is None:
        return None, "公開元と公開先の履歴を比較できない"
    behind, ahead = map(int, comparison.split())
    if not ahead:
        return None, None
    return PublicationCandidate(checkout, head, upstream, upstream_head, bool(behind)), None


def observe_repository(repo: typing.Any, checkout: IntegrationCheckout | None = None) -> RepositoryObservation:
    """登録対象の系統ブランチの未公開の統合と、既定ブランチへの未反映を観測する。  pyfltr: allow-comment"""
    branch = public_branch(repo)
    if branch is None:
        return RepositoryObservation(repo.key, publication_problem=f"{repo.worktree} の公開系統を特定できない")
    upstream = f"origin/{branch}"
    upstream_ref = f"refs/remotes/{upstream}"
    upstream_head = run_git(repo.worktree, "rev-parse", "--verify", "--quiet", upstream_ref)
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
        history = run_git(repo.worktree, "log", "--reverse", "--format=%H%x00%ct%x00%B%x1e", f"{upstream_head}..{head}")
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
    unreleased_at, unreleased_wis, unpublished_release, release = None, set(), None, None
    default = run_git(repo.worktree, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if default and default != upstream and head and unpublished:
        # 取り込んだリリースの採番は、WIを記すcommitが無くても系統ブランチを追跡する環境へ届ける。  pyfltr: allow-comment
        released = run_git(repo.worktree, "merge-base", head, f"refs/remotes/{default}")
        if released and run_git(repo.worktree, "merge-base", "--is-ancestor", released, upstream_head) is None:
            unpublished_release = released
            if oldest is None:
                stamp = run_git(repo.worktree, "log", "-1", "--format=%ct", released)
                oldest = (released, float(stamp)) if stamp else None
    if default and default != upstream:
        unreleased_at, unreleased_wis = unreleased_content(repo.worktree, default, upstream_head) or (None, set())
        if unreleased_at is not None:
            release = m.PublishGoal(
                checkout=str(repo.worktree),
                branch=branch,
                oid=upstream_head,
                remote="origin",
                ref=f"refs/heads/{default.removeprefix('origin/')}",
            )
    return RepositoryObservation(
        repo.key,
        len(names),
        oldest[0] if oldest else None,
        oldest[1] if oldest else None,
        unreleased_at,
        urgent_wis(unreleased_wis, repo.key.partition("@")[0]),
        urgent_wis(names, repo.key.partition("@")[0]),
        unpublished_release,
        release,
        candidate,
        problem,
    )


def unreleased_content(worktree: pathlib.Path, released: str, candidate: str) -> tuple[float | None, set[str]] | None:
    """`candidate`から`released`へ未反映のcommitの最古の時刻と記すWI。Gitの失敗はNone。  pyfltr: allow-comment"""
    found = _release_content.unreleased(worktree, released, candidate)
    if not found:
        return None if found is None else (None, set())
    unreleased = run_git(worktree, "log", "--reverse", "--format=%P%x00%ct%x00%B%x1e", f"{released}..{candidate}")
    if unreleased is None:
        return None
    records = [record.strip("\n").split("\x00", 2) for record in unreleased.split("\x1e")]
    commits = [(" " in fields[0], float(fields[1]), fields[2]) for fields in records if len(fields) == 3]
    # 最古の時刻は内容を足したcommitを優先し、解消だけが未反映ならmergeの時刻を使う。  pyfltr: allow-comment
    stamped = [stamp for merge, stamp, _ in commits if not merge] or [stamp for _, stamp, _ in commits]
    if not stamped:
        return None, set()
    return stamped[0], {name for _, _, body in commits for name in _WI_LINE.findall(body)}


def atk_command(*arguments: str) -> list[str]:
    return [sys.executable, str(_ROOT / "agent_toolkit" / "atk.py"), *arguments]


def child_environment() -> dict[str, str]:
    """背景の子（観測・定期確認・振り返り）の環境。起動の仕様と会話開始の入力を継がせない。  pyfltr: allow-comment"""
    drop = (orchestrator.RESTART_SPEC_ENV, mcp_environment.SESSION_START_INPUT_ENV)
    return plugin_environment.direct_environment(_ROOT, orchestrator.child_env(drop=drop))


def service_versions() -> tuple[str, ...]:
    try:
        result = process_tree.run_with_timeout(
            atk_command("serve", "versions"),
            env=child_environment(),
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


def observe(now: float, version_mismatches: tuple[str, ...], *, scheduler_id: str = "") -> m.Observed:
    if scheduler_id:
        renew_leases(scheduler_id, now)
    queue = read_queue()
    notices, problems = _repository_items(now, version_mismatches)
    return m.Observed(queue=queue.model_copy(update={"problems": (*queue.problems, *problems)}), notices=notices)


def read_queue() -> m.QueueSnapshot:
    notes = uwi_scan.private_notes_root()
    if notes is None:
        return m.QueueSnapshot(problems=("private-notesを解決できない",))
    background_sync.schedule(notes)
    try:
        snapshots = listing.configured_repo_snapshot(notes, partial_results=True)
    except _ERRORS as error:
        return m.QueueSnapshot(problems=(f"WIキューを読めない: {error}",))
    rows: list[m.QueueRow] = []
    problems = [f"{snapshot.repository.repo_id}: {snapshot.problem}" for snapshot in snapshots if snapshot.problem]
    for snapshot in snapshots:
        branch = snapshot.repository.branch
        for path, repo, text, state, kind in snapshot.entries:
            if state not in (WI_STATE_INBOX, WI_STATE_PROCESSING) or kind is None:
                continue
            metadata = (parse_frontmatter(text) or ({}, ""))[0]
            answered = kind != WI_TYPE_UWI or uwi_scan.is_uwi_answered(text)
            merge_branch = metadata.get("merge_branch") if kind == WI_TYPE_AWI else None
            rows.append(
                m.QueueRow(
                    file=path.name,
                    repo=repo,
                    branch=branch,
                    type=kind,
                    state=state,
                    ready=state == WI_STATE_INBOX and answered and path.name in snapshot.readiness.ready,
                    priority=priority_of(metadata),
                    source=parse_source(text),
                    merge_branch=str(merge_branch) if merge_branch and parse_source(text) == "implement" else None,
                    summary=body_summary(text, 300)[:300],
                    owner=_owner(metadata) if state == WI_STATE_PROCESSING else None,
                )
            )
    unique = {(row.repo, row.file): row for row in rows}
    return m.QueueSnapshot(rows=tuple(sorted(unique.values(), key=lambda row: row.file)), problems=tuple(problems))


def settled_states(names: typing.Collection[str]) -> dict[str, str]:
    """キューを離れたWI（保留・採用・却下）の状態。読めない時と見つからないWIは含めない。  pyfltr: allow-comment"""
    notes = uwi_scan.private_notes_root()
    if notes is None or not names:
        return {}
    states = (WI_STATE_HOLD, WI_STATE_ADOPTED, WI_STATE_REJECTED)
    try:
        return {path.name: state for path, _r, _t, state, _k in entries.iter_entries(notes, states, None) if path.name in names}
    except _ERRORS:
        return {}


def _owner(metadata: dict) -> str | None:
    held = lease.Lease.parse(metadata.get(lease.KEY))
    return held.session if held else None


def renew_leases(scheduler_id: str, now: float) -> None:
    notes = uwi_scan.private_notes_root()
    if notes is None:
        return
    observer = lease.observer({children.SESSION_ENV: scheduler_id})
    lease.reconcile(notes, now=datetime.datetime.fromtimestamp(now, datetime.UTC), observer=observer)


def _repository_items(now: float, version_mismatches: tuple[str, ...]) -> tuple[tuple[m.Item, ...], tuple[str, ...]]:
    try:
        repositories = config_settings.resolve_configured_repositories()
    except _ERRORS as error:
        return (), (f"登録リポジトリを解決できない: {error}",)
    observations: list[RepositoryObservation] = []
    problems = []
    for repository in repositories:
        try:
            observations.append(_observe_repository(repository))
        except _ERRORS as error:
            problems.append(f"{repository.repo_id}: 公開状況を観測できない: {error}")
    by_target = {observation.target: observation for observation in observations}
    items = tuple(_item(notice, by_target.get(notice.target)) for notice in evaluate(now, observations, version_mismatches))
    return items, tuple(problems)


def _observe_repository(repository: config_settings.ConfiguredRepository) -> RepositoryObservation:
    """統合先checkout（`atk lane integrate`の既定の統合先と同じ作業ツリー）を渡して公開元を観測する。  pyfltr: allow-comment"""
    branch = public_branch(repository)
    if branch is None:
        return observe_repository(repository)
    try:
        worktree = lane_integration_input.default_target_worktree(repository.worktree, branch)
    except (OSError, ValueError) as error:
        return RepositoryObservation(repository.key, publication_problem=str(error))
    return observe_repository(repository, IntegrationCheckout(worktree, branch))


def _item(item: Notice, observation: RepositoryObservation | None) -> m.Item:
    candidate = observation.publication if observation else None
    goal = observation.release if item.action in ("release", "urgent_release") and observation else None
    if item.kind == "publish" and candidate is not None:
        goal = m.PublishGoal(
            checkout=str(candidate.checkout.worktree),
            branch=candidate.checkout.branch,
            oid=candidate.head,
            remote=candidate.upstream.removeprefix("refs/remotes/").partition("/")[0],
            ref=f"refs/heads/{candidate.upstream.removeprefix('refs/remotes/').partition('/')[2]}",
        )
    # 期限前でもurgentのWIが未公開に残れば、公開するかを判断へ渡す（分岐していれば渡さない）。  # pyfltr: allow-comment
    early = bool(
        item.kind == "publish"
        and item.action is None
        and goal is not None
        and observation is not None
        and observation.unpublished_urgent
        and candidate is not None
        and not candidate.diverged
    )
    action = typing.cast(typing.Any, item.action)
    return m.Item(id=item.id, kind=item.kind, target=item.target, text=item.text, action=action, goal=goal, early=early)


def capacity() -> m.CapacityObserved:
    """容量の窓の外部の観測。観測できない値は0や余裕ありと見なさずNoneで返す。  pyfltr: allow-comment"""
    return m.CapacityObserved(cpu_pressure=cpu_pressure(), usage_headroom=usage_headroom())


def cpu_pressure() -> float | None:
    """1分の負荷平均をコア数で割った値。負荷平均の無いWindowsでは1秒間のCPU使用率で代える。  pyfltr: allow-comment"""
    with contextlib.suppress(OSError, AttributeError):
        return round(os.getloadavg()[0] / (os.cpu_count() or 1), 3)
    try:
        import psutil  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        return round(psutil.cpu_percent(interval=1.0) / 100, 3)
    except ImportError, OSError, RuntimeError:
        return None


def usage_headroom() -> float | None:
    """利用枠の残りの比率の最小。利用枠を1つも観測していなければNone。  pyfltr: allow-comment"""
    try:
        used = [
            float(window["used_percent"])
            for window in usage_observation.snapshot()["current_windows"]
            if window.get("used_percent") is not None
        ]
    except OSError, ValueError, KeyError, TypeError:
        return None
    if not used:
        return None
    return round(max(0.0, min(1.0, *((100 - value) / 100 for value in used))), 3)
