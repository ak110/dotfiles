"""巡回の起動コマンドが観測する対象リポジトリ・配布物の状態と、観測から「次にやること」を求める判定。

`process_loop_schedule`が観測の結果を状態ファイルへ保存し、統括へ配送する。  pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import hashlib
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any

from agent_toolkit._atk import config_repositories
from agent_toolkit._atk.wi import process_loop_release
from agent_toolkit._common import display_time, process_tree
from agent_toolkit._git import release_content as _release_content

INSPECTION_INTERVAL_SECONDS = 1800
_WI_LINE = re.compile(r"^WI:\s*(\S+)", re.MULTILINE)


ROTATE_SECONDS = 10800
"""前の区切り（統括の会話の開始）から区切りの時機を知らせるまでの秒数。  pyfltr: allow-comment"""


ROTATE_LIMIT_SECONDS = 72000
"""統括の会話の稼働がこの秒数に達したら、区切りの時機を改めて知らせる。  pyfltr: allow-comment"""


PUBLISH_COUNT = 10


PUBLISH_SECONDS = 9000
"""未公開の統合の汎用の期限（件数と、最古の未公開commitからの秒数）。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Item:
    id: str
    kind: str
    target: str
    text: str
    action: str | None = None
    """常駐スケジューラーがこの通知で始める公開の種類（期限に達したpublishと便・緊急便）。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class IntegrationCheckout:
    worktree: pathlib.Path
    branch: str
    selection: pathlib.Path | None = None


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
    unleased: tuple[str, ...] = ()
    """リース導入前に着手したprocessingの項目のファイル名。自動では戻さないため統括に判断を求める。  pyfltr: allow-comment"""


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
            Item(identifier, "release_check", repo.target, text, action)
            for identifier, text, action in process_loop_release.release_notices(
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
    if context.unleased:
        names = "、".join(context.unleased)
        items.append(
            Item(
                f"unleased_processing:{hashlib.sha256(names.encode()).hexdigest()[:16]}",
                "unleased_processing",
                "",
                f"リース導入前に着手したprocessingの項目: {names}。旧版の担当がまだ処理中なら戻すと二重に処理するため、"
                "自動では戻さない。担当の一覧と`atk wi show`の経緯で処理が止まったと確かめた項目だけ"
                "`atk wi return-to-inbox <名前>`で戻す。判断できなければユーザーへ確認する",
            )
        )
    return items


def run_git(repo: pathlib.Path, *args: str) -> str | None:
    from agent_toolkit._git import command  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return command.optional_output(list(args), repo, timeout=30)


def public_branch(repo: Any) -> str | None:
    if repo.branch is not None:
        return str(repo.branch)
    current = run_git(repo.worktree, "symbolic-ref", "--quiet", "--short", "HEAD")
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


def observe_repository(repo: Any, checkout: IntegrationCheckout | None = None) -> RepositoryObservation:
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
    unreleased_at, unreleased_wis, unpublished_release = None, set(), None
    default = run_git(repo.worktree, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if default and default != upstream and head and unpublished:
        # 取り込んだリリースの採番は、WIを記すcommitが無くても系統ブランチを追跡する環境へ届ける。  pyfltr: allow-comment
        released = run_git(repo.worktree, "merge-base", head, f"refs/remotes/{default}")
        if released and run_git(repo.worktree, "merge-base", "--is-ancestor", released, upstream_head) is None:
            unpublished_release = released
            if oldest is None:
                stamp = run_git(repo.worktree, "log", "-1", "--format=%ct", released)
                oldest = (released, float(stamp)) if stamp else None
    if default and default != upstream and _release_content.unreleased(repo.worktree, default, upstream_head):
        unreleased = run_git(repo.worktree, "log", "--reverse", "--format=%P%x00%ct%x00%B%x1e", f"{default}..{upstream_head}")
        records = [record.strip("\n").split("\x00", 2) for record in (unreleased or "").split("\x1e")]
        commits = [(" " in fields[0], float(fields[1]), fields[2]) for fields in records if len(fields) == 3]
        # 最古の時刻は内容を足したcommitを優先し、解消だけが未反映ならmergeの時刻を使う。  pyfltr: allow-comment
        stamped = [stamp for merge, stamp, _ in commits if not merge] or [stamp for _, stamp, _ in commits]
        if stamped:
            unreleased_at = stamped[0]
            unreleased_wis = {name for _, _, body in commits for name in _WI_LINE.findall(body)}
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


def atk_command(*arguments: str) -> list[str]:
    root = pathlib.Path(__file__).resolve().parents[3]
    return [sys.executable, str(root / "agent_toolkit" / "atk.py"), *arguments]


def child_environment() -> dict[str, str]:
    from agent_toolkit._atk.wi import process_loop_env  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common import plugin_environment  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    root = pathlib.Path(__file__).resolve().parents[3]
    return plugin_environment.direct_environment(root, process_loop_env.compaction_env(process_loop_env.child_env()))


def observe_service_versions() -> tuple[str, ...]:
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


def configured_repositories() -> tuple[Any, ...]:
    from agent_toolkit._atk import config  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return config.resolve_configured_repositories()
