"""外部情報の調査で読む情報源を、前回読んだ位置より後の分だけ取得する。  pyfltr: allow-comment

取得した投稿・記事・変更履歴の本文は標準出力でモデルへ渡すだけにし、本モジュールが書く状態ファイルには
情報源ごとの読んだ位置（投稿ID、バージョン番号、日時）とアカウントIDの対応を残す。
読んだ位置は回の結果のUWIを保存した後に確定し（`commit_positions`）、実際に読めた情報源だけを進める。
件数の上限で読み残した区間は、X APIでは情報源ごとの未読区間として残し、次回は新しい分より先に読む。
変更履歴とモデルが調べる情報源は、モデルが`mark_read`で読めたと記録した分だけ進める。
取得できたのに、読了も読めなかった理由も記録していない情報源（`unread_sources`）が残る間は、
`atk wi add`が回の結果のUWIを保存しない。保存の後で回を未完了にすると、再実行で同じ報告が重複するためである。

X APIは従量課金であり、利用開始の設定と認証がそろうまで呼ばない。1回の件数には上限を置く。
資格情報は読み取り専用のBearer Token（app-only認証）だけを使い、値は出力・状態・ログへ出さない。
"""

from __future__ import annotations

import datetime
import itertools
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from typing import Any, Literal

from agent_toolkit._atk import (
    config,
    config_repositories,
    config_settings,
    research_subscriptions,
    weekly_schedule,
)
from agent_toolkit._atk.research_feed import _X_EPOCH_MS as _X_EPOCH_MS
from agent_toolkit._atk.research_feed import INITIAL_DAYS as INITIAL_DAYS
from agent_toolkit._atk.research_feed import MODEL_SOURCES as MODEL_SOURCES
from agent_toolkit._atk.research_feed import RELEASE_EXCERPT_CHARS as RELEASE_EXCERPT_CHARS
from agent_toolkit._atk.research_feed import RESULT_UWI as RESULT_UWI
from agent_toolkit._atk.research_feed import X_API_BASE as X_API_BASE
from agent_toolkit._atk.research_feed import X_MIN_RESULTS as X_MIN_RESULTS
from agent_toolkit._atk.research_feed import X_SEARCH_WINDOW as X_SEARCH_WINDOW
from agent_toolkit._atk.research_feed import X_TOKEN_VARIABLE as X_TOKEN_VARIABLE
from agent_toolkit._atk.research_feed import Collection as Collection
from agent_toolkit._atk.research_feed import Fetch as Fetch
from agent_toolkit._atk.research_feed import ResearchState as ResearchState
from agent_toolkit._atk.research_feed import SourceError as SourceError
from agent_toolkit._atk.research_feed import SourceResult as SourceResult
from agent_toolkit._atk.research_feed import SubscriptionCandidate as SubscriptionCandidate
from agent_toolkit._atk.research_feed import XBudget as XBudget
from agent_toolkit._atk.research_feed import _get_json as _get_json
from agent_toolkit._atk.research_feed import _Pending as _Pending
from agent_toolkit._atk.research_feed import _read_x_source as _read_x_source
from agent_toolkit._atk.research_feed import _ReleaseItem as _ReleaseItem
from agent_toolkit._atk.research_feed import _scrub as _scrub
from agent_toolkit._atk.research_feed import _SourceItem as _SourceItem
from agent_toolkit._atk.research_feed import _summary as _summary
from agent_toolkit._atk.research_feed import _x_lower as _x_lower
from agent_toolkit._atk.research_feed import _x_page as _x_page
from agent_toolkit._atk.research_feed import _x_source_limit as _x_source_limit
from agent_toolkit._atk.research_feed import _x_time as _x_time
from agent_toolkit._atk.research_feed import api_time_text
from agent_toolkit._atk.research_feed import read_x as read_x
from agent_toolkit._atk.research_feed import x_token as x_token
from agent_toolkit._atk.wi import layout, sync
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._common import network_failures, network_retry, session_review
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git

GITHUB_PAGES = 10

TIMEOUT_SECONDS = 30
_USER_AGENT = "agent-toolkit-weekly-research"

CLAUDE_CODE_REPOSITORY = "anthropics/claude-code"
CLAUDE_CODE_CHANGELOG = f"https://raw.githubusercontent.com/{CLAUDE_CODE_REPOSITORY}/main/CHANGELOG.md"
GITHUB_RELEASES = {
    "claude-agent-sdk": "anthropics/claude-agent-sdk-python",
    "codex": "openai/codex",
    "opencode": "anomalyco/opencode",
    "mcp-spec": "modelcontextprotocol/modelcontextprotocol",
    "mcp-python-sdk": "modelcontextprotocol/python-sdk",
}
ANTIGRAVITY_CHANGELOG = "https://antigravity.google/docs/changelog?tab=cli"


def _directory() -> pathlib.Path:
    return session_review.directory() / "weekly"


def positions_path() -> pathlib.Path:
    return _directory() / "research-positions.json"


def pending_path() -> pathlib.Path:
    return _directory() / "research-positions-pending.json"


def _read(path: pathlib.Path) -> dict[str, Any]:
    try:
        return session_review.read(path)
    except FileNotFoundError:
        return {}


def load_state() -> ResearchState:
    state = _read(positions_path())
    return {
        "positions": dict(state.get("positions", {})),
        "user_ids": dict(state.get("user_ids", {})),
        "gaps": dict(state.get("gaps", {})),
    }


def _pending(slot: str) -> dict[str, Any]:
    pending = _read(pending_path())
    if pending.get("slot") != slot:
        raise ValueError(
            Check.MISTAKE.explain(f"回 {slot} の取得結果が無い。先に `atk run-script research-sources` を実行する")
        )
    return pending


def mark_read(slot: str, sources: tuple[str, ...]) -> list[str]:
    pending = _pending(slot)
    review_positions = {
        **dict.fromkeys(pending.get("model_sources", []), pending["collected_at"]),
        **pending.get("release_positions", {}),
    }
    _require_recordable(sources, {*review_positions, *pending.get("review_sources", [])})
    marked = {source: review_positions[source] for source in sources if source in review_positions}
    pending["read"] = {**pending.get("read", {}), **marked, **{source: None for source in sources if source not in marked}}
    pending["unreadable"] = {key: value for key, value in pending.get("unreadable", {}).items() if key not in sources}
    session_review.write(pending_path(), pending)
    return list(sources)


def _require_recordable(sources: Iterable[str], recordable: set[str]) -> None:
    if unknown := [source for source in sources if source not in recordable]:
        raise ValueError(Check.MISTAKE.explain(f"読取を記録できない情報源: {', '.join(unknown)}"))


def mark_unreadable(slot: str, reasons: dict[str, str]) -> list[str]:
    pending = _pending(slot)
    _require_recordable(reasons, set(pending.get("review_sources", [])))
    if empty := [source for source, reason in reasons.items() if not reason.strip()]:
        raise ValueError(Check.MISTAKE.explain(f"読めなかった操作と結果が空の情報源: {', '.join(empty)}"))
    pending["unreadable"] = {**pending.get("unreadable", {}), **reasons}
    pending["read"] = {key: value for key, value in pending.get("read", {}).items() if key not in reasons}
    session_review.write(pending_path(), pending)
    return list(reasons)


def unread_sources(slot: str) -> list[str]:
    """取得できたのに、読了も読めなかった理由も記録していない情報源を返す。  pyfltr: allow-comment"""
    pending = _read(pending_path())
    if pending.get("slot") != slot:
        return []
    recorded = {*pending.get("read", {}), *pending.get("unreadable", {})}
    return [source for source in pending.get("review_sources", []) if source not in recorded]


def commit_positions(slot: str) -> bool:
    pending = _read(pending_path())
    if pending.get("slot") != slot:
        return False
    state = load_state()
    # 読めなかったXの投稿は、位置も未読区間も進めず次回に読み直す。  # pyfltr: allow-comment
    skipped = {source for source in pending.get("unreadable", {}) if source.startswith("x:")}
    state["positions"].update({key: value for key, value in pending.get("positions", {}).items() if key not in skipped})
    state["positions"].update({key: value for key, value in pending.get("read", {}).items() if value is not None})
    state["user_ids"].update(pending.get("user_ids", {}))
    for source, gap in pending.get("gaps", {}).items():
        if source in skipped:
            continue
        if gap:
            state["gaps"][source] = gap
        else:
            state["gaps"].pop(source, None)
    _directory().mkdir(parents=True, exist_ok=True)
    session_review.write(positions_path(), state)
    pending_path().unlink(missing_ok=True)
    return True


def _retryable_public_read(error: Exception) -> bool:
    return network_failures.is_incomplete_response(error) or network_retry.is_transient_error(error)


def default_fetch(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, **headers})

    def read(remaining: float) -> tuple[int, bytes]:
        with urllib.request.urlopen(request, timeout=remaining) as response:  # noqa: S310  # 取得先は固定のhttpsのURLに限る。
            return response.status, response.read()

    try:
        return network_retry.retry_call(read, deadline=time.monotonic() + TIMEOUT_SECONDS, retry_if=_retryable_public_read)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read()


class _XNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _paid_x_fetch(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, **headers})
    try:
        with urllib.request.build_opener(_XNoRedirect()).open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _release_item(version: str, text: str, url: str) -> _ReleaseItem:
    truncated = len(text) > RELEASE_EXCERPT_CHARS
    return {
        "version": version,
        "url": url,
        "text": text[:RELEASE_EXCERPT_CHARS] + "…" if truncated else text,
        "truncated": truncated,
        "comparison_required": any(line.strip().lstrip("#").strip() not in {"", version} for line in text.splitlines()),
    }


def _changelog_sections(body: bytes) -> list[tuple[str, str]]:
    sections = re.split(r"(?m)^## +", body.decode("utf-8", errors="replace"))[1:]
    return [(version.strip(), text.strip()) for version, _newline, text in (section.partition("\n") for section in sections)]


def _claude_code_baseline(fetch: Fetch, now: datetime.datetime) -> str | None:
    """日付を持たない変更履歴の、収集の7日前の時点で先頭に記載されていたバージョンを返す。  pyfltr: allow-comment"""
    until = api_time_text(now - datetime.timedelta(days=INITIAL_DAYS))
    query = urllib.parse.urlencode({"path": "CHANGELOG.md", "until": until, "per_page": "1"})
    commits = _get_json(
        fetch,
        f"https://api.github.com/repos/{CLAUDE_CODE_REPOSITORY}/commits?{query}",
        {"Accept": "application/vnd.github+json"},
    )
    if not isinstance(commits, list):
        raise SourceError("変更履歴のcommit一覧の形式が想定と異なる")
    if not commits:
        return None
    sha = commits[0].get("sha") if isinstance(commits[0], dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise SourceError("変更履歴のcommitの識別子が想定と異なる")
    status, body = fetch(f"https://raw.githubusercontent.com/{CLAUDE_CODE_REPOSITORY}/{sha}/CHANGELOG.md", {})
    if status != 200:
        raise SourceError(f"7日前の変更履歴を読めない: HTTP {status}")
    sections = _changelog_sections(body)
    return sections[0][0] if sections else None


def read_claude_code(fetch: Fetch, position: str | None, *, now: datetime.datetime) -> SourceResult:
    status, body = fetch(CLAUDE_CODE_CHANGELOG, {})
    if status != 200:
        raise SourceError(f"HTTP {status}")
    sections = _changelog_sections(body)
    versions = [version for version, _text in sections]
    reason = ""
    stop = position
    if position is None or position not in versions:
        # 前回のバージョンがないか履歴に残っていなければ、7日前の先頭より後の変更を読む。  # pyfltr: allow-comment
        stop = _claude_code_baseline(fetch, now)
        if position is not None:
            reason = f"前回のバージョン {position} が変更履歴にないため、7日前のバージョンより新しい項目を読んだ"
        if stop is not None and stop not in versions:
            raise SourceError(f"前回のバージョンも7日前のバージョン {stop} も変更履歴に見つからない")
    items: list[_SourceItem] = []
    for version, text in sections:
        if version == stop:
            break
        url = f"https://github.com/{CLAUDE_CODE_REPOSITORY}/blob/main/CHANGELOG.md"
        items.append(_release_item(version, text, url))
    return SourceResult("changelog:claude-code", "read", reason, items, versions[0] if versions else position, baseline=stop)


def read_github_releases(
    fetch: Fetch, name: str, repository: str, position: str | None, *, now: datetime.datetime
) -> SourceResult:
    since = datetime.datetime.fromisoformat(position or (now - datetime.timedelta(days=INITIAL_DAYS)).isoformat())
    items: list[_SourceItem] = []
    latest = since
    for page in range(1, GITHUB_PAGES + 1):
        releases = _get_json(
            fetch,
            f"https://api.github.com/repos/{repository}/releases?per_page=100&page={page}",
            {"Accept": "application/vnd.github+json"},
        )
        if not isinstance(releases, list):
            raise SourceError("リリース一覧の形式が想定と異なる")
        reached = not releases
        for release in releases:
            published = release.get("published_at") if isinstance(release, dict) else None
            if not isinstance(published, str) or release.get("draft"):
                continue
            published_at = datetime.datetime.fromisoformat(published.replace("Z", "+00:00"))
            if published_at.tzinfo is None:
                raise SourceError("リリースの公開日時にタイムゾーンが無い")
            if published_at <= since:
                reached = True
                continue
            tag = release.get("tag_name")
            if not isinstance(tag, str) or not tag:
                raise SourceError("リリースのタグを読み取れない")
            text = release.get("body")
            if text is not None and not isinstance(text, str):
                raise SourceError("リリースの本文を読み取れない")
            url = f"https://github.com/{repository}/releases/tag/{urllib.parse.quote(tag, safe='')}"
            items.append({**_release_item(tag, text or "", url), "published_at": published_at.astimezone().isoformat()})
            latest = max(latest, published_at)
        if reached:
            return SourceResult(f"changelog:{name}", "read", items=items, position=latest.astimezone().isoformat())
    # 前回の位置まで届かないまま上限のページに達した回は、位置を進めず未読の区間を残す。  # pyfltr: allow-comment
    raise SourceError(f"前回の位置より後のリリースが{GITHUB_PAGES * 100}件を超え、全てを読めなかった")


_X_POST = re.compile(
    r"https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/"
    rf"({research_subscriptions.ACCOUNT})/status/([0-9]+)(?![a-zA-Z0-9_])",
    re.IGNORECASE | re.ASCII,
)
_ZENN_ARTICLE = re.compile(r"https?://zenn\.dev/([a-z0-9_-]+)/(?:articles|books)/([a-z0-9_-]+)", re.IGNORECASE | re.ASCII)
_NORM_PATHS = (
    "AGENTS.md",
    "CLAUDE.md",
    ".claude/rules",
    ".claude/skills",
    ".agents/skills",
    "agent-toolkit/skills",
    "agent-basics/skills",
)


def repositories() -> config_repositories.Repositories:
    return config_settings.repository_settings(check_paths=False)


def _norm_paths(registered: config_repositories.Repositories) -> Iterator[tuple[pathlib.Path, pathlib.Path]]:
    roots = {pathlib.Path(item["path"]).resolve() for item in registered.values() if item.get("path")}
    for root in sorted(roots):
        if not root.is_dir():
            continue
        result = git.run(["ls-files", "-z", "--", *_NORM_PATHS], root, capture_output=True, text=True)
        if result.returncode == 0:
            yield from ((root, root / path) for path in result.stdout.split("\0") if path.endswith(".md"))


def _reference_texts(notes: pathlib.Path, registered: config_repositories.Repositories, *, year: int | None) -> Iterator[str]:
    wi_paths = (
        (notes, path)
        for path in layout.iter_entry_paths(notes)
        if year is None or path.relative_to(notes).parts[0] == str(year)
    )
    for root, path in itertools.chain(wi_paths, _norm_paths(registered)):
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        # 過去の調査結果の再引用で自分の提案を押し上げない。  # pyfltr: allow-comment
        entry = parse_frontmatter(text) if root == notes else None
        if entry is None or not str(entry[0].get("weekly_slot", "")).startswith("research@"):
            yield text


def subscription_candidates(
    texts: Iterable[str], accounts: tuple[str, ...] = (), *, limit: int | None = 10
) -> list[SubscriptionCandidate]:
    already = research_subscriptions.account_identities(accounts)
    documents: Counter[tuple[Literal["x", "zenn"], str]] = Counter()
    references: dict[tuple[Literal["x", "zenn"], str], set[str]] = defaultdict(set)
    for text in texts:
        found: set[tuple[Literal["x", "zenn"], str]] = set()
        for source, pattern in (("x", _X_POST), ("zenn", _ZENN_ARTICLE)):
            for author, reference in pattern.findall(text):
                key = (source, author.lower())
                if source != "x" or key[1] not in already:
                    found.add(key)
                    references[key].add(reference.lower())
        documents.update(found)
    ranked = sorted(references, key=lambda key: (-len(references[key]), -documents[key], key))
    return [
        {
            "source": source,
            "author": author,
            "references": len(references[source, author]),
            "documents": documents[source, author],
        }
        for source, author in ranked[:limit]
    ]


def subscription_evidence(
    registered: config_repositories.Repositories,
    *,
    year: int | None = None,
    limit: int | None = 10,
    include_subscribed: bool = False,
) -> tuple[research_subscriptions.Subscriptions, list[SubscriptionCandidate]]:
    notes = research_subscriptions.root()
    with sync.repo_lock(notes):
        sync.pull_with_recent_reuse(notes)
        subscriptions = research_subscriptions.read(notes)
        accounts = () if include_subscribed else subscriptions.get("accounts", ())
        return subscriptions, subscription_candidates(_reference_texts(notes, registered, year=year), accounts, limit=limit)


def select_x_sources(
    slot: str, accounts: tuple[str, ...], queries: tuple[str, ...], budget: XBudget
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    timeline, search = X_MIN_RESULTS["timeline"], X_MIN_RESULTS["search"]
    max_accounts = min(len(accounts), budget.max_users)
    # 満杯でも両方の種別が進むよう、検索へ最小枠を半分まで先に取る。  # pyfltr: allow-comment
    reserved_queries = min(len(queries), budget.max_posts // (2 * search)) if max_accounts else 0
    account_count = min(max_accounts, (budget.max_posts - search * reserved_queries) // timeline)
    query_count = min(len(queries), (budget.max_posts - timeline * account_count) // search)
    _work, date = weekly_schedule.parse_slot_id(slot)
    week = date.toordinal() // 7

    def weekly_slice(values: tuple[str, ...], count: int) -> tuple[str, ...]:
        if count >= len(values):
            return values
        start = (week * count) % len(values)
        return (values + values)[start : start + count]

    return weekly_slice(accounts, account_count), weekly_slice(queries, query_count)


def collect(slot: str, *, fetch: Fetch | None = None, now: datetime.datetime | None = None) -> Collection:
    registered = repositories()
    subscriptions, candidates = subscription_evidence(registered)
    x_fetch = fetch or _paid_x_fetch
    fetch = fetch or default_fetch
    now = now or datetime.datetime.now(datetime.UTC)
    state = load_state()
    positions = state["positions"]
    results: list[SourceResult] = []
    try:
        results.append(read_claude_code(fetch, positions.get("changelog:claude-code"), now=now))
    except (OSError, ValueError, SourceError) as error:
        results.append(SourceResult("changelog:claude-code", "failed", redact_secrets(str(error))))
    for name, repository in GITHUB_RELEASES.items():
        try:
            results.append(read_github_releases(fetch, name, repository, positions.get(f"changelog:{name}"), now=now))
        except (OSError, ValueError, SourceError) as error:
            results.append(SourceResult(f"changelog:{name}", "failed", redact_secrets(str(error))))
    enabled = config.resolve_mutable_setting("weekly_research_x_api") == "true"
    budget = XBudget(
        max_posts=config_settings.X_MAX_POSTS,
        max_users=config_settings.X_MAX_USERS,
    )
    accounts, queries = subscriptions.get("accounts", ()), subscriptions.get("queries", ())
    token = None
    x_failure = None
    if enabled and (accounts or queries):
        try:
            token = x_token()
        except SourceError as error:
            x_failure = str(error)
    if x_failure is not None:
        sources = [f"x:account:{account}" for account in accounts] + [f"x:search:{query}" for query in queries]
        results.extend(SourceResult(source, "failed", x_failure) for source in sources)
        user_ids: dict[str, str] = {}
    else:
        selected_accounts, selected_queries = (accounts, queries)
        if enabled and token is not None:
            selected_accounts, selected_queries = select_x_sources(slot, accounts, queries, budget)
        x_results, user_ids = read_x(
            x_fetch,
            state,
            accounts=selected_accounts,
            queries=selected_queries,
            budget=budget,
            now=now,
            enabled=enabled,
            token=token,
        )
        results.extend(x_results)
        results.extend(
            SourceResult(f"x:{kind}:{value}", "skipped", "取得上限に合わせた輪番の対象外")
            for kind, all_values, selected in (("account", accounts, selected_accounts), ("search", queries, selected_queries))
            for value in all_values
            if value not in selected
        )
    read = [result for result in results if result.status == "read"]
    model_sources = {
        **MODEL_SOURCES,
        **{f"web:tools:{repository}": f"{repository}が使う主要なツールと言語処理系の変更履歴" for repository in registered},
    }
    # 指針を更新できない環境では評判を読まないため、読了も求めない。  # pyfltr: allow-comment
    reputation_updatable = registered.get("github.com/ak110/dotfiles", {"edit": "deny"}).get("edit") != "deny"
    initial = (now - datetime.timedelta(days=INITIAL_DAYS)).astimezone().isoformat()
    baselines = {
        **dict.fromkeys((f"changelog:{name}" for name in GITHUB_RELEASES), initial),
        "web:antigravity": initial,
        **{result.source: result.baseline for result in read if result.baseline},
    }
    pending: _Pending = {
        "slot": slot,
        "collected_at": now.astimezone().isoformat(),
        "positions": {
            **{source: baseline for source, baseline in baselines.items() if source not in positions},
            **{result.source: result.position for result in read if result.source.startswith("x:") and result.position},
        },
        "release_positions": {
            result.source: result.position for result in read if result.source.startswith("changelog:") and result.position
        },
        "gaps": {result.source: result.gap for result in read if result.source.startswith("x:")},
        "user_ids": user_ids,
        "model_sources": list(model_sources),
        "review_sources": [
            *(result.source for result in read if result.items),
            *(source for source in model_sources if source != "web:model-reputation" or reputation_updatable),
        ],
    }
    _directory().mkdir(parents=True, exist_ok=True)
    session_review.write(pending_path(), pending)
    return {
        "slot": slot,
        "x_api": {"enabled": enabled, "posts_read": budget.posts, "users_looked_up": budget.users},
        "x_subscriptions": {"accounts": list(accounts), "queries": list(queries)},
        "subscription_candidates": candidates,
        "sources": [_summary(result) for result in results],
        "model_sources": [
            {
                "source": source,
                "what": what,
                "since": positions.get(source, initial),
                **({"url": ANTIGRAVITY_CHANGELOG} if source == "web:antigravity" else {}),
            }
            for source, what in model_sources.items()
        ],
        "result_uwi": RESULT_UWI,
    }
