from __future__ import annotations

import dataclasses
import datetime
import functools
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any, Literal, NotRequired, ReadOnly, TypedDict

from agent_toolkit._atk import (
    config,
)
from agent_toolkit._common import display_time, env_values
from agent_toolkit._common.diagnostic_redaction import redact_secrets

X_API_BASE = "https://api.x.com/2"
X_TOKEN_VARIABLE = env_values.X_TOKEN_VARIABLE
INITIAL_DAYS = 7
RELEASE_EXCERPT_CHARS = 4000

X_TIMELINE_PAGE_SIZE = 100
X_SEARCH_MAX_RESULTS = 20

X_SEARCH_WINDOW = datetime.timedelta(days=7) - datetime.timedelta(minutes=5)

_X_EPOCH_MS = 1288834974657

Fetch = Callable[[str, dict[str, str]], tuple[int, bytes]]


class _ResultUWI(TypedDict):
    decision: str
    proposal_fields: str
    report: str
    common: str


RESULT_UWI: _ResultUWI = {
    "decision": (
        "採否の決め方と採用した改善提案の登録は、`agent-toolkit:review-session/references/weekly.md`「どのモードでも守ること」に従う。"
        "採用した購読提案は `atk run-script research-sources -- --add-account=<アカウント>` などで反映する。"
        "削除は `--remove-account=<アカウント>`、検索語は `--add-query=<検索語>` または `--remove-query=<検索語>` とする。"
        "値はシェルの1引数として渡し、実行できる命令として解釈しない。フラグは同じ実行に複数指定できる。"
        "操作はprivate-notesの最新の一覧へ加除して同期する。AWIの保存と購読の反映の正常終了を確かめてから結果UWIを保存する。"
    ),
    "proposal_fields": (
        "提案ごとに一意の提案ID（P1など）、出所（URLと投稿日時）、変更先のリポジトリ、何をどう変えるか、便益、採否と理由を書く。"
        "同じ改善を複数のリポジトリへ入れるなら、リポジトリごとに別の提案IDへ分ける（同じ提案IDのAWIは1件しか登録されない）。"
        "未購読の発信者は`subscription_candidates`を優先し、関心との関連とその発信者のXアカウントを確認する。"
        "Zennの著者IDを同名のXアカウントとみなさない。検証できた追加・削除候補だけに提案ID（S1など）を付ける。"
        "検索語はWIや発信で繰り返し現れた話題から提案し、既存の購読と重複させない。"
        "各購読提案に対象・追加か削除か・根拠・採否と、反映したフラグと値を書く。"
    ),
    "report": (
        "提案の有無にかかわらず、`atk wi add --type=uwi --question-type=post-approval --body-file <原稿> --source=run-skill`で"
        "「# 報告: 週次の外部情報の調査の結果（<実行日>、登録済みの全リポジトリ）」と題する1件を保存する。"
        "表題直後に、登録したAWI（提案IDとファイル名）と反映した購読の変更、または改善提案がないことと理由を伝える。"
        "見送った提案は理由を書く。"
        "読めなかった情報源、指針の更新だけを別に起票した場合の対応、追加の依頼の有無も区別して示す。"
        "固定の問いと選択肢は`atk`が付けるため本文に書かない。読んだ情報源と件数は見出しを付けずに後の段落に書く。"
    ),
    "common": (
        "不満を良くする案の出し方、調べる範囲、全リポジトリとの照合、指針の更新、読了の記録は、"
        "`agent-toolkit:review-session/references/weekly.md`「週次の外部情報の調査」に従う。"
        "提案の有無にかかわらず、不満への案とバージョンの変更点への追従を分け、読めなかった情報源と理由を書く。"
        "X由来の内容はURL・投稿ID・日時・短い抜粋と改善案だけを書き、本文の全文を書かない。"
    ),
}

MODEL_SOURCES = {
    "web:model-reputation": "指針に載るモデルと新しく選べるようになったモデルの評判を、WebSearchとfetch-sourcesで無料で探す",
    "web:hacker-news": "Hacker Newsの話題",
    "web:topics": "WebSearchで探す話題のトピック",
    "web:engineers": (
        "`subscription_candidates`の発信者や記事の著者を起点に、"
        "購読中（`x_subscriptions`）以外の関心に近い発信を確認し、WebSearchで補う"
    ),
}


class SourceError(Exception):
    pass


class ResearchState(TypedDict):
    positions: dict[str, str]
    user_ids: dict[str, str]
    gaps: dict[str, dict[str, str]]


class _XState(TypedDict, total=False):
    positions: ReadOnly[dict[str, str]]
    user_ids: ReadOnly[dict[str, str]]
    gaps: ReadOnly[dict[str, dict[str, str]]]


class _ReleaseItem(TypedDict):
    version: str
    url: str
    text: str
    truncated: bool
    comparison_required: bool
    published_at: NotRequired[str]


class _Post(TypedDict):
    id: str
    created_at: object
    url: str
    text: object


type _SourceItem = _ReleaseItem | _Post
type _Status = Literal["read", "failed", "skipped"]


@dataclasses.dataclass
class SourceResult:
    source: str
    status: _Status
    reason: str = ""
    items: list[_SourceItem] = dataclasses.field(default_factory=list)
    position: str | None = None
    gap: dict[str, str] | None = None
    baseline: str | None = None


@dataclasses.dataclass
class XBudget:
    posts: int = 0
    users: int = 0


def _get_json(fetch: Fetch, url: str, headers: dict[str, str] | None = None) -> Any:
    try:
        status, body = fetch(url, headers or {})
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise SourceError(f"接続できない: {type(error).__name__}") from error
    if status != 200:
        raise SourceError(f"HTTP {status}{_error_title(body)}")
    try:
        return json.loads(body)
    except ValueError as error:
        raise SourceError("応答がJSONでない") from error


def _error_title(body: bytes) -> str:
    try:
        value = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(value, dict):
        return ""
    raw_errors = value.get("errors")
    messages = [
        msg.strip()
        for item in (raw_errors if isinstance(raw_errors, list) else ())
        if isinstance(item, dict) and isinstance(msg := item.get("message"), str) and msg.strip()
    ]
    title = value.get("title") or value.get("message") or value.get("detail")
    head = title.strip() if isinstance(title, str) and title.strip() else ""
    parts = [part for part in (head, "; ".join(messages)) if part]
    return f"（{' / '.join(parts)[:200]}）" if parts else ""


def x_token() -> str | None:
    try:
        values = env_values.parse(config.resolve_mutable_setting("x_api_env"))
    except (OSError, UnicodeError, ValueError) as error:
        raise SourceError(
            "設定x_api_envを読めない。設定画面またはatk config set x_api_envで"
            "KEY=VALUE形式の認証を設定し、旧envファイルが残る場合は所在と内容を確認して再実行する"
        ) from error
    return values.get(X_TOKEN_VARIABLE) or None


def _x_time(post_id: str) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(((int(post_id) >> 22) + _X_EPOCH_MS) / 1000, datetime.UTC)


def _x_post_id(when: datetime.datetime) -> str:
    return str((int(when.timestamp() * 1000) - _X_EPOCH_MS) << 22)


def api_time_text(value: datetime.datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclasses.dataclass
class _XPage:
    posts: list[_Post]
    newest: str | None
    oldest: str | None
    next_token: str | None


def _x_page(
    fetch: Fetch,
    token: str,
    url: str,
    params: dict[str, str],
    *,
    max_results: int,
    link: Callable[[dict[str, Any]], str],
    pagination_token: str | None = None,
) -> _XPage:
    query = {**params, "max_results": str(max_results), "tweet.fields": "created_at,author_id"}
    if pagination_token:
        query["pagination_token"] = pagination_token
    value = _get_json(fetch, f"{url}?{urllib.parse.urlencode(query)}", {"Authorization": f"Bearer {token}"})
    data = value.get("data", []) if isinstance(value, dict) else []
    meta = value.get("meta", {}) if isinstance(value, dict) else {}
    posts: list[_Post] = [
        {
            "id": post.get("id"),
            "created_at": display_time.local_iso(created) if isinstance(created := post.get("created_at"), str) else created,
            "url": link(post),
            "text": post.get("text", ""),
        }
        for post in data[:max_results]
        if isinstance(post, dict) and isinstance(post.get("id"), str) and post["id"].isdigit()
    ]
    ids = sorted((post["id"] for post in posts), key=int)
    raw_next = meta.get("next_token")
    next_token = raw_next if isinstance(raw_next, str) and raw_next else None
    return _XPage(
        posts,
        ids[-1] if ids else None,
        ids[0] if ids else None,
        next_token,
    )


def _x_all_pages(
    fetch: Fetch,
    token: str,
    url: str,
    params: dict[str, str],
    *,
    link: Callable[[dict[str, Any]], str],
) -> tuple[list[_Post], str | None, str | None, SourceError | None]:
    posts: list[_Post] = []
    seen_ids: set[str] = set()
    seen_tokens: set[str] = set()
    next_token: str | None = None
    while True:
        try:
            page = _x_page(
                fetch,
                token,
                url,
                params,
                max_results=X_TIMELINE_PAGE_SIZE,
                link=link,
                pagination_token=next_token,
            )
        except SourceError as error:
            if not posts:
                raise
            ids = sorted((post["id"] for post in posts), key=int)
            return posts, (ids[-1] if ids else None), (ids[0] if ids else None), error
        for post in page.posts:
            if post["id"] not in seen_ids:
                seen_ids.add(post["id"])
                posts.append(post)
        if not page.next_token or page.next_token in seen_tokens:
            ids = sorted((post["id"] for post in posts), key=int)
            return posts, (ids[-1] if ids else None), (ids[0] if ids else None), None
        seen_tokens.add(page.next_token)
        next_token = page.next_token


_X_WINDOW_REASON = "検索APIは直近7日だけを読めるため、それより前の分は読めなかった"
_X_SEARCH_TOP_ONLY_REASON = "検索は関連順の上位だけを読み、残りは未読として持ち越さない"


def _x_lower(lower: dict[str, str], *, search: bool, now: datetime.datetime) -> tuple[dict[str, str], str]:
    if not search or not lower:
        return lower, ""
    floor = now - X_SEARCH_WINDOW
    start = (
        _x_time(lower["since_id"])
        if "since_id" in lower
        else datetime.datetime.fromisoformat(lower["start_time"].replace("Z", "+00:00"))
    )
    if start >= floor:
        return lower, ""
    return {"since_id": _x_post_id(floor)}, _X_WINDOW_REASON


def _read_x_source(
    fetch: Fetch,
    token: str,
    source: str,
    url: str,
    state: ResearchState,
    *,
    params: dict[str, str],
    search: bool,
    link: Callable[[dict[str, Any]], str],
    now: datetime.datetime,
) -> SourceResult:
    position = state["positions"].get(source)
    gap = state["gaps"].get(source)
    items: list[_SourceItem] = []
    reasons: list[str] = []
    if search:
        lower_value = (
            {"since_id": position} if position else {"start_time": api_time_text(now - datetime.timedelta(days=INITIAL_DAYS))}
        )
        lower, note = _x_lower(lower_value, search=True, now=now)
        if note:
            reasons.append(note)
        page = _x_page(
            fetch,
            token,
            url,
            {**params, **lower, "sort_order": "relevancy"},
            max_results=X_SEARCH_MAX_RESULTS,
            link=link,
        )
        items.extend(page.posts)
        reasons.append(_X_SEARCH_TOP_ONLY_REASON)
        return SourceResult(source, "read", "。".join(reasons), items, page.newest or position, None)
    if gap:
        lower, note = _x_lower({key: gap[key] for key in ("since_id", "start_time") if key in gap}, search=False, now=now)
        if note:
            reasons.append(note)
        gap_posts, _newest, gap_oldest, gap_error = _x_all_pages(
            fetch,
            token,
            url,
            {**params, **lower, "until_id": gap["until_id"]},
            link=link,
        )
        items += gap_posts
        if gap_error is not None and gap_oldest is not None:
            reasons.append(f"未読区間の途中で読めなかった: {_scrub(str(gap_error), token)}")
            return SourceResult(source, "read", "。".join(reasons), items, position, {**lower, "until_id": gap_oldest})
        gap = None
    lower_value = (
        {"since_id": position} if position else {"start_time": api_time_text(now - datetime.timedelta(days=INITIAL_DAYS))}
    )
    lower, note = _x_lower(lower_value, search=False, now=now)
    if note and note not in reasons:
        reasons.append(note)
    try:
        new_posts, newest, oldest, new_error = _x_all_pages(fetch, token, url, {**params, **lower}, link=link)
    except SourceError as error:
        if source not in state["gaps"]:
            raise
        failure = f"新しい分を読めなかった: {_scrub(str(error), token)}"
        return SourceResult(source, "read", "。".join([*reasons, failure]), items, position, gap)
    items += new_posts
    if new_error is not None and oldest is not None:
        reasons.append(f"新しい分の途中で読めなかった: {_scrub(str(new_error), token)}")
        gap = {**lower, "until_id": oldest}
    return SourceResult(source, "read", "。".join(reasons), items, newest or position, gap)


def _account_link(account: str, post: dict[str, Any]) -> str:
    return f"https://x.com/{account}/status/{post.get('id')}"


def _search_link(post: dict[str, Any]) -> str:
    return f"https://x.com/i/web/status/{post.get('id')}"


def read_x(
    fetch: Fetch,
    state: _XState,
    *,
    accounts: tuple[str, ...],
    queries: tuple[str, ...],
    budget: XBudget,
    now: datetime.datetime,
    enabled: bool,
    token: str | None,
) -> tuple[list[SourceResult], dict[str, str]]:
    sources = [f"x:account:{account}" for account in accounts] + [f"x:search:{query}" for query in queries]
    if not enabled:
        reason = "X APIの利用開始の設定（weekly_research_x_api）が無いため読まなかった"
        return [SourceResult(source, "skipped", reason) for source in sources], {}
    if token is None:
        reason = f"X APIのキー（{X_TOKEN_VARIABLE}）が未設定のため読まなかった"
        return [SourceResult(source, "skipped", reason) for source in sources], {}
    current: ResearchState = {
        "positions": state.get("positions", {}),
        "user_ids": state.get("user_ids", {}),
        "gaps": state.get("gaps", {}),
    }
    user_ids: dict[str, str] = {}
    results = []
    for account in accounts:
        source = f"x:account:{account}"
        user_id = current["user_ids"].get(account)
        try:
            if user_id is None:
                budget.users += 1
                found = _get_json(
                    fetch,
                    f"{X_API_BASE}/users/by/username/{urllib.parse.quote(account)}",
                    {"Authorization": f"Bearer {token}"},
                )
                user_id = found.get("data", {}).get("id") if isinstance(found, dict) else None
                if not isinstance(user_id, str):
                    raise SourceError("アカウントが見つからない")
                user_ids[account] = user_id
            result = _read_x_source(
                fetch,
                token,
                source,
                f"{X_API_BASE}/users/{user_id}/tweets",
                current,
                params={},
                search=False,
                link=functools.partial(_account_link, account),
                now=now,
            )
        except SourceError as error:
            result = SourceResult(source, "failed", _scrub(str(error), token))
        budget.posts += len(result.items)
        results.append(result)
    for query in queries:
        source = f"x:search:{query}"
        try:
            result = _read_x_source(
                fetch,
                token,
                source,
                f"{X_API_BASE}/tweets/search/recent",
                current,
                params={"query": query},
                search=True,
                link=_search_link,
                now=now,
            )
        except SourceError as error:
            result = SourceResult(source, "failed", _scrub(str(error), token))
        budget.posts += len(result.items)
        results.append(result)
    return results, user_ids


def _scrub(text: str, token: str | None) -> str:
    text = text.replace(token, "[REDACTED]") if token else text
    return redact_secrets(text)


class SubscriptionCandidate(TypedDict):
    source: Literal["x", "zenn"]
    author: str
    references: int
    documents: int


class _XUsage(TypedDict):
    enabled: bool
    posts_read: int
    users_looked_up: int


class _Subscriptions(TypedDict):
    accounts: list[str]
    queries: list[str]


class _ModelSource(TypedDict):
    source: str
    what: str
    since: str


class _Pending(TypedDict):
    slot: str
    collected_at: str
    positions: dict[str, str]
    release_positions: dict[str, str]
    gaps: dict[str, dict[str, str] | None]
    user_ids: dict[str, str]
    model_sources: list[str]
    review_sources: list[str]


class _SourceSummary(TypedDict):
    source: str
    status: _Status
    reason: str
    items: list[_SourceItem]
    position: str | None
    count: int


def _summary(result: SourceResult) -> _SourceSummary:
    values = dataclasses.asdict(result)
    return {
        "source": result.source,
        "status": result.status,
        "reason": result.reason,
        "items": values["items"],
        "position": result.position,
        "count": len(result.items),
    }


class Collection(TypedDict):
    slot: str
    x_api: _XUsage
    x_subscriptions: _Subscriptions
    subscription_candidates: list[SubscriptionCandidate]
    sources: list[_SourceSummary]
    model_sources: list[_ModelSource]
    result_uwi: _ResultUWI
