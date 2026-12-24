"""wi-stage-costsの`period`が、レビューの指摘を消費と同じレーン・roundで結び付ける集計。

実行レビューは、private-notesに保存したレビュー指摘管理表（`*.exec-review.tsv`）の指摘の区分を、レーンのroundの消費へ結ぶ。
セルフレビューは、担当の返却の`未解決の指摘数`を、その担当の消費と入力トークンへ並べる。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import datetime
import pathlib
import re
from collections.abc import Callable
from typing import Any

import draft_review_rounds
import yaml
from agent_toolkit._common import display_time
from agent_toolkit._review import review_table_format as format_table
from cost_metrics import SavedReviewTable, _history, saved_review_tables
from wi_stage_costs_records import (
    _STAGES,
    _TABLE_SUFFIX,
    _TOKEN_KEYS,
    _add,
    _non_cache,
    _Session,
    _total,
    _Usage,
)

FIRST_ROUND = "初回の指摘"
UNCLASSIFIED = "区分なし"
NO_FINDINGS = "前roundの指摘なし"
CATEGORIES = (FIRST_ROUND, *format_table.CLASSIFICATION_VALUES, UNCLASSIFIED, NO_FINDINGS)
SELF_REVIEW_ROLES = tuple(role for role, stage in _STAGES.items() if stage == "セルフレビュー")
TABLE_MARGIN = datetime.timedelta(days=2)
"""期間の開始より前に保存した表も、期間内に取り込んだレーンへ結ぶため読む幅。

結べなかった表は期間内の表だけを数える。 pyfltr: allow-comment(判断の理由)
"""
INTEGRATION_SLACK = datetime.timedelta(hours=1)
"""取り込みの後にレビュー指摘管理表を保存するレーンも結ぶため、稼働期間の終わりを延ばす幅。 pyfltr: allow-comment(判断の理由)"""
_DIRECT_TABLE = re.compile(r"^wi-[0-9a-f]+-(\d{8}-\d{6}-\d{3})" + re.escape(_TABLE_SUFFIX) + "$")
_ISSUE_COUNT = re.compile(r"^(?:- )?未解決の指摘数:[ \t]*(\S[^\n]*)$", re.MULTILINE)
_EXEC_ROUNDS = "実行レビュー"


def table_wis(path: pathlib.Path) -> tuple[str, list[str]]:
    """表の命名の種類と、表が扱うWIのファイル名を返す。

    直接実装の表（`wi-<短縮OID>-<先頭WIのstem>.exec-review.tsv`）は名前の先頭WI、
    処理対象WI一覧と同名の表は同名の一覧（`<stem>.md`）のfrontmatterの`related_wis`から得る。
    pyfltr: allow-comment(判断の理由)
    """
    direct = _DIRECT_TABLE.match(path.name)
    if direct:
        return "direct", [f"{direct[1]}.md"]
    plan = path.with_name(path.name.removesuffix(_TABLE_SUFFIX) + ".md")
    try:
        text = plan.read_text(encoding="utf-8")
    except OSError, UnicodeError:
        return "plan", []
    parts = text.split("---", 2) if text.startswith("---") else []
    try:
        front = yaml.safe_load(parts[1]) if len(parts) == 3 else None
    except yaml.YAMLError:
        front = None
    related = front.get("related_wis") if isinstance(front, dict) else None
    return "plan", [str(name) for name in related or [] if isinstance(name, str)]


def _withdrawn(row: list[str]) -> bool:
    origin = format_table.carried_origin(row[3])
    return origin is not None and row[6] == format_table.withdrawn_reason(origin, int(row[0]))


def table_findings(table: SavedReviewTable) -> dict[int, collections.Counter[str]]:
    """表の指摘を、roundごとに区分で数える。

    担当の記録と実装時の判断の行（`cost_metrics.saved_review_tables`が指摘から外す行）と、取り下げた行は数えない。
    round 1の指摘は`初回の指摘`、round 2以降で区分を読めない指摘は`区分なし`とする。
    pyfltr: allow-comment(判断の理由)
    """
    found: dict[int, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for _, row in table.rows:
        if _withdrawn(row):
            continue
        number = int(row[0])
        category = format_table.classification(row[3]) if number >= 2 else FIRST_ROUND
        found[number][category if category in CATEGORIES else UNCLASSIFIED] += 1
    return found


def _matches(mentions: set[str], name: str) -> bool:
    return any(mention == name or mention.endswith(name) for mention in mentions)


def _active(lane: dict[str, Any], at: datetime.datetime) -> bool:
    """表を保存した時刻が、レーンの起動から最後の取り込みの後`INTEGRATION_SLACK`までに入るか。
    pyfltr: allow-comment(判断の理由)
    """
    launched = display_time.parse_or_utc(lane.get("launched_at"))
    ends = [
        stamp for event in lane.get("integrations", []) if (stamp := display_time.parse_or_utc(event.get("at"))) is not None
    ]
    return (launched is None or launched <= at) and (not ends or at <= max(ends) + INTEGRATION_SLACK)


def link_tables(
    tables: list[SavedReviewTable],
    lanes: list[dict[str, Any]],
    mentions: list[set[str]],
    unique_names: set[str],
    period: tuple[datetime.datetime, datetime.datetime],
) -> tuple[dict[int, list[SavedReviewTable]], dict[str, Any]]:
    """表をレーンの1回分へ結ぶ。

    表のWIを`lanes`の`wis`に持つレーンが1つなら、そのレーンへ結ぶ（`wi`）。
    複数なら、表を保存した時刻（private-notesで最初に追加した時刻）が稼働期間に入るレーンが1つのときに結ぶ。
    WIで1つに決まらなければ、その表のファイル名を会話に含み、保存した時刻が稼働期間に入るレーン（WIで候補が複数ならその中）が
    1つのときに結ぶ（`mention`）。
    稼働期間はレーンの起動から最後の取り込みの後`INTEGRATION_SLACK`までで、他のレーンの表を参照しただけの会話を除くために使う。
    同名の表が複数ある名前は会話から区別できないため、会話では結ばない。
    1つのレーンが複数の表を持つときは、同じround番号の指摘を合算する。 pyfltr: allow-comment(判断の理由)
    """
    links: dict[int, list[SavedReviewTable]] = collections.defaultdict(list)
    linked: collections.Counter[str] = collections.Counter()
    unlinked: collections.Counter[str] = collections.Counter()
    naming: collections.Counter[str] = collections.Counter()
    samples: list[str] = []
    candidates = 0
    for table in tables:
        kind, wis = table_wis(table.path)
        in_period = period[0] <= table.timestamp <= period[1]
        candidates += in_period
        by_wi = [index for index, lane in enumerate(lanes) if set(lane["wis"]) & set(wis)]
        active_wi = [index for index in by_wi if _active(lanes[index], table.timestamp)]
        if len(by_wi) == 1 or len(active_wi) == 1:
            links[by_wi[0] if len(by_wi) == 1 else active_wi[0]].append(table)
            linked["wi"] += in_period
            continue
        pool = by_wi or range(len(lanes))
        mentioned = (
            [index for index in pool if _matches(mentions[index], table.path.name)] if table.path.name in unique_names else []
        )
        by_mention = [index for index in mentioned if _active(lanes[index], table.timestamp)]
        if len(by_mention) == 1:
            links[by_mention[0]].append(table)
            linked["mention"] += in_period
            continue
        if not in_period:
            continue
        if len(active_wi) > 1 or len(by_mention) > 1:
            reason = "複数のレーンに該当"
        elif mentioned:
            reason = "会話にあるレーンの稼働期間外"
        elif not wis:
            reason = "WIを読めずレーンの会話にも無い"
        else:
            reason = "WIのレーンが母集団に無い"
        unlinked[reason] += 1
        naming[kind] += 1
        if len(samples) < 20:
            samples.append(table.path.name)
    return links, {
        "candidates": candidates,
        "linked": dict(linked),
        "unlinked": dict(unlinked),
        "unlinked_by_naming": dict(naming),
        "unlinked_samples": samples,
    }


def _category_bucket() -> dict[str, Any]:
    return {"findings": 0, "generated_rounds": 0, "tokens": dict.fromkeys(_TOKEN_KEYS, 0.0)}


def lane_findings(lane: dict[str, Any], tables: list[SavedReviewTable]) -> dict[str, Any]:
    """レーンの実行レビューのround k（2以上）の消費を、round k-1の指摘の区分へ件数の比で配る。

    round kは、round k-1の指摘を直した後の再レビューとして生じたものとみなす。
    round k-1の指摘が表になければ`前roundの指摘なし`へ入れる。 pyfltr: allow-comment(判断の理由)
    """
    found: dict[int, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for table in tables:
        for number, counts in table_findings(table).items():
            found[number].update(counts)
    rounds = lane["rounds"].get(_EXEC_ROUNDS, {})
    categories: dict[str, dict[str, Any]] = collections.defaultdict(_category_bucket)
    for counts in found.values():
        for name, count in counts.items():
            categories[name]["findings"] += count
    for key, bucket in rounds.items():
        number = int(key)
        if number < 2:
            continue
        previous = found.get(number - 1)
        shares = {name: count / sum(previous.values()) for name, count in previous.items()} if previous else {NO_FINDINGS: 1.0}
        for name, share in shares.items():
            categories[name]["generated_rounds"] += 1
            for token in _TOKEN_KEYS:
                categories[name]["tokens"][token] += share * bucket["tokens"].get(token, 0)
    return {
        "tables": [table.path.name for table in tables],
        "findings_by_round": {str(number): dict(counts) for number, counts in sorted(found.items())},
        "categories": categories,
        "table_rounds_without_cost": sorted(number for number in found if str(number) not in rounds),
    }


def _later_rounds(lane: dict[str, Any]) -> tuple[int, dict[str, int]]:
    tokens = dict.fromkeys(_TOKEN_KEYS, 0)
    count = 0
    for key, bucket in lane["rounds"].get(_EXEC_ROUNDS, {}).items():
        if int(key) >= 2:
            count += 1
            _add(tokens, bucket["tokens"])
    return count, tokens


def _token_view(tokens: dict[str, float]) -> dict[str, int]:
    rounded = {key: round(value) for key, value in tokens.items()}
    return {"total_tokens": _total(rounded), "non_cache_tokens": _non_cache(rounded)}


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def summarize_findings(lanes: list[dict[str, Any]]) -> dict[str, Any]:
    """方式ごとに、区分別の指摘数・生んだround数・round 2以降の消費とその割合を合算する。

    割合の分母は、表を結べたレーンのround 2以降の消費である。表を結べなかったレーンのround 2以降は別に示す。
    pyfltr: allow-comment(判断の理由)
    """
    categories: dict[str, dict[str, Any]] = {name: _category_bucket() for name in CATEGORIES}
    linked_tokens = dict.fromkeys(_TOKEN_KEYS, 0)
    unlinked_tokens = dict.fromkeys(_TOKEN_KEYS, 0)
    linked_rounds = unlinked_rounds = linked_lanes = without_cost = 0
    for lane in lanes:
        count, tokens = _later_rounds(lane)
        findings = lane.get("exec_review_findings")
        if findings is None:
            unlinked_rounds += count
            _add(unlinked_tokens, tokens)
            continue
        linked_lanes += 1
        linked_rounds += count
        _add(linked_tokens, tokens)
        without_cost += len(findings["table_rounds_without_cost"])
        for name, value in findings["categories"].items():
            target = categories[name]
            target["findings"] += value["findings"]
            target["generated_rounds"] += value["generated_rounds"]
            for token in _TOKEN_KEYS:
                target["tokens"][token] += value["tokens"][token]
    total, non_cache = _total(linked_tokens), _non_cache(linked_tokens)
    rows = {}
    for name, value in categories.items():
        view = _token_view(value["tokens"])
        rows[name] = {
            "findings": value["findings"],
            "generated_rounds": value["generated_rounds"],
            **view,
            "share_of_later_rounds": _share(view["total_tokens"], total),
            "share_of_later_rounds_non_cache": _share(view["non_cache_tokens"], non_cache),
        }
    return {
        "linked_lanes": linked_lanes,
        "lanes_without_table": len(lanes) - linked_lanes,
        "later_rounds_linked": {"rounds": linked_rounds, "total_tokens": total, "non_cache_tokens": non_cache},
        "later_rounds_unlinked": {
            "rounds": unlinked_rounds,
            "total_tokens": _total(unlinked_tokens),
            "non_cache_tokens": _non_cache(unlinked_tokens),
        },
        "table_rounds_without_cost": without_cost,
        "categories": rows,
    }


def exec_review_findings(
    notes: pathlib.Path,
    lanes: list[dict[str, Any]],
    mentions: list[set[str]],
    period: tuple[datetime.datetime, datetime.datetime],
) -> dict[str, Any]:
    """期間（と前の`TABLE_MARGIN`）に保存した表をレーンへ結び、各レーンに`exec_review_findings`を付ける。
    pyfltr: allow-comment(判断の理由)
    """
    saved = saved_review_tables(notes, _history(notes), period[0] - TABLE_MARGIN, period[1])
    links, stats = link_tables(saved.tables, lanes, mentions, saved.unique_names(), period)
    for index, tables in links.items():
        lanes[index]["exec_review_findings"] = lane_findings(lanes[index], tables)
    return {**stats, "unreadable": saved.unreadable, "without_history": saved.without_history}


def _issue_count(body: str) -> int | None:
    values = _ISSUE_COUNT.findall(body)
    return int(values[0]) if len(values) == 1 and values[0].isascii() and values[0].isdigit() else None


def self_review_sessions(
    sessions: dict[str, _Session], children: dict[str, list[_Session]], lane_sessions: list[str]
) -> list[_Session]:
    """レーン担当の配下（孫以下を含む）のセルフレビューの担当を返す。 pyfltr: allow-comment(判断の理由)"""
    found: list[_Session] = []
    pending = [child for session_id in lane_sessions for child in children.get(session_id, [])]
    seen: set[str] = set()
    while pending:
        item = pending.pop()
        if item.session_id in seen:
            continue
        seen.add(item.session_id)
        if item.role in SELF_REVIEW_ROLES:
            found.append(item)
        pending.extend(children.get(item.session_id, []))
    return sorted(found, key=lambda item: item.session_id)


def _role_bucket() -> dict[str, Any]:
    return {
        "sessions": 0,
        "sessions_with_returns": 0,
        "returns": 0,
        "returns_with_count": 0,
        "returns_without_count": 0,
        "first_return_findings": 0,
        "first_return_zero": 0,
        "all_return_findings": 0,
        "sessions_with_count": 0,
        "tokens": dict.fromkeys(_TOKEN_KEYS, 0),
        "counted_tokens": dict.fromkeys(_TOKEN_KEYS, 0),
    }


def self_review_costs(
    items: list[_Session], receipts: dict[str, list[draft_review_rounds._Receipt]], usage: Callable[[str], _Usage]
) -> dict[str, Any]:
    """セルフレビューの担当を役割ごとにまとめ、返却の指摘数と担当の消費・入力トークンを並べる。

    指摘数は各返却の`未解決の指摘数`で、担当ごとの最初の返却の値（`first_return_findings`）と全返却の合計を示す。
    再レビューの返却は直した後に残る指摘を数えるため、新しく見つかった欠陥の数は最初の返却の値に近い。
    返却に`未解決の指摘数`がない担当（`similar-review`など）は`returns_without_count`に数え、指摘数を0と区別する。
    入力トークンは、新規入力・キャッシュ作成・キャッシュ読取の合計（読み込みの量）である。
    返却を記録から読めない担当もあるため、指摘1件あたりの消費は指摘数を読めた担当（`sessions_with_count`）の消費で割る。
    pyfltr: allow-comment(判断の理由)
    """
    roles: dict[str, dict[str, Any]] = collections.defaultdict(_role_bucket)
    for item in items:
        bucket = roles[str(item.role)]
        bucket["sessions"] += 1
        tokens = usage(item.session_id).tokens()
        _add(bucket["tokens"], tokens)
        returns = receipts.get(item.session_id, [])
        bucket["sessions_with_returns"] += bool(returns)
        counts = [_issue_count(receipt.body) for receipt in returns]
        bucket["returns"] += len(counts)
        bucket["returns_with_count"] += sum(count is not None for count in counts)
        bucket["returns_without_count"] += sum(count is None for count in counts)
        bucket["all_return_findings"] += sum(count or 0 for count in counts)
        first = next((count for count in counts if count is not None), None)
        if first is not None:
            bucket["first_return_findings"] += first
            bucket["first_return_zero"] += first == 0
            bucket["sessions_with_count"] += 1
            _add(bucket["counted_tokens"], tokens)
    return {
        role: {
            **value,
            "total_tokens": _total(value["tokens"]),
            "non_cache_tokens": _non_cache(value["tokens"]),
            "input_tokens_with_cache": _total(value["tokens"]) - value["tokens"]["output_tokens"],
            "counted_non_cache_tokens": _non_cache(value["counted_tokens"]),
            "non_cache_tokens_per_first_finding": round(_non_cache(value["counted_tokens"]) / value["first_return_findings"])
            if value["first_return_findings"]
            else None,
        }
        for role, value in sorted(roles.items())
    }


def collect_receipts(roots: list[pathlib.Path], index: pathlib.Path | None) -> dict[str, list[draft_review_rounds._Receipt]]:
    """セッション記録の`wait`の受領から、担当ごとの返却を時刻順に返す（`draft_review_rounds.collect`を再利用する）。
    pyfltr: allow-comment(判断の理由)
    """
    collected = draft_review_rounds.collect(roots, index=index)
    found: dict[str, list[draft_review_rounds._Receipt]] = collections.defaultdict(list)
    for receipt in collected.receipts:
        found[receipt.session].append(receipt)
    return found
