from __future__ import annotations

import ast
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import draft_review_records
import filelock
from agent_toolkit._agents_server import wait_summary
from agent_toolkit._common import derived_index, state_paths
from agent_toolkit._common.agents_server_tools import MCP_NAMESPACES
from draft_review_records import (
    _DRAFT_ROLE,
    _FIELD,
    _decode,
    _encode,
    _extract,
    _hash_text,
    _Record,
    _Request,
    _request_fields,
)
from draft_review_records import OTHER_ROLES as OTHER_ROLES


class _Receipt(NamedTuple):
    timestamp: datetime
    session: str
    digest: str
    judgments: list[dict[str, str]]
    body: str
    order: int


class _Collected(NamedTuple):
    series: dict[str, str]
    receipts: list[_Receipt]
    requests: dict[str, list[_Request]]
    roles: dict[str, str]


CLASSIFICATIONS = ("前回から残存", "修正に起因", "前回の見落とし", "新しい変更", "要求追加", "区分なし")


_INDEX_MAX_BYTES = 64 * 1024 * 1024
_CHECKPOINT_RECORDS = 256
_SCRIPT_ROOT = Path(__file__).resolve().parent
_EXTRACTION_MODULES = ("agent_toolkit._common.session_record_data", "session_evidence_calls")


def _index_version() -> str:
    """派生索引の指紋を、記録ごとの抽出の結果を左右するソースと定数だけから求める。

    抽出で値だけを使う外部定数は、その定義元の推移依存をたどらず値を含める。  pyfltr: allow-comment
    """
    constants = [
        wait_summary.TERMINAL_LINE_PREFIX,
        wait_summary.WAIT_BODY_START_PREFIX,
        wait_summary.WAIT_BODY_END_PREFIX,
        list(MCP_NAMESPACES),
    ]

    own = derived_index.executable_tree((_SCRIPT_ROOT / Path(draft_review_records.__file__).name).read_bytes())
    scripts = [derived_index.code_version(name, script_root=_SCRIPT_ROOT, executable_only=True) for name in _EXTRACTION_MODULES]
    return _hash_text(json.dumps([ast.dump(own), constants, scripts], ensure_ascii=False))


def _indexed_records(paths: list[Path], index: Path) -> dict[str, _Record]:
    listed = []
    unlisted = {}
    unlisted_count = 0
    for path in paths:
        try:
            listed.append((str(path), path, derived_index.identity(path.stat())))
        except OSError:
            unlisted_count += 1
            if (record := _extract(path)) is not None:
                unlisted[str(path)] = record
    checkpoint = derived_index.Checkpoint(every=_CHECKPOINT_RECORDS, max_bytes=_INDEX_MAX_BYTES)
    code = _index_version()
    index.parent.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(index.with_suffix(".lock"), timeout=3):
        records = derived_index.refreshed(
            index, code, listed, lambda _key, path: _extract(path), _encode, _decode, checkpoint=checkpoint
        )
    print(
        f"投入前レビュー索引: 解析={len(paths) if checkpoint.overflow else checkpoint.digested + unlisted_count}件、"
        f"再利用={0 if checkpoint.overflow else checkpoint.reused}件、"
        f"容量={0 if checkpoint.overflow else checkpoint.bytes_saved} bytes、上限={checkpoint.max_bytes} bytes",
        file=sys.stderr,
    )
    return records | unlisted


def index_path(roots: list[Path]) -> Path:
    key = _hash_text(json.dumps(sorted({str(root.resolve()) for root in roots})))
    return state_paths.state_dir() / "session-review" / "draft-review-index" / f"{key}.json"


def collect(roots: list[Path], *, index: Path | None = None) -> _Collected:
    parents: dict[str, str] = {}
    reviewers: dict[str, str] = {}
    receipts: dict[tuple[datetime, str, str], _Receipt] = {}
    requests: dict[str, list[_Request]] = defaultdict(list)
    paths = sorted({path.resolve() for root in roots for path in ([root] if root.is_file() else root.rglob("*.jsonl"))})
    indexed = None
    if index is not None:
        try:
            indexed = _indexed_records(paths, index)
        except (OSError, filelock.Timeout) as error:
            print(f"投入前レビュー索引を利用できないため全件を読む: {error}", file=sys.stderr)
    for path in paths:
        record = indexed.get(str(path)) if indexed is not None else _extract(path)
        if record is None:
            continue
        parents.update(record.parents)
        reviewers.update(record.reviewers)
        for session, rows in record.requests.items():
            requests[session].extend(rows)
        for timestamp, session, digest, _revision, judgments, body in record.receipts:
            key = (timestamp, session, digest)
            receipts.setdefault(key, _Receipt(*key, judgments, body, len(receipts)))
    series: dict[str, str] = {}
    roles: dict[str, str] = {}
    for session in reviewers.keys() | parents.keys():
        chain = [session]
        while chain[-1] in parents and parents[chain[-1]] not in chain:
            chain.append(parents[chain[-1]])
        chain_roles = {reviewers[item] for item in chain if item in reviewers}
        if len(chain_roles) == 1:
            series[session] = chain[-1]
            roles[session] = chain_roles.pop()
    return _Collected(series, sorted(receipts.values(), key=lambda row: (row.timestamp, row.order)), requests, roles)


def _latest_request(collected: _Collected, receipt: _Receipt) -> _Request | None:
    candidates = [row for row in collected.requests.get(receipt.session, ()) if row.timestamp <= receipt.timestamp]
    if not candidates:
        return None
    latest = max(row.timestamp for row in candidates)
    prompts = {row.digest: row for row in candidates if row.timestamp == latest}
    return next(iter(prompts.values())) if len(prompts) == 1 else None


def _request_identity(
    prompt: str, params: dict[str, object], path: str, path_ids: set[str], series_ids: set[str]
) -> str | None:
    if params:
        identity = params.get("要求識別子")
        if not isinstance(identity, str) or identity not in series_ids:
            return None
        return identity if params.get("原稿") == path or identity in path_ids else None
    if path not in prompt:
        return None
    matches = {
        match[2].strip("`") for line in prompt.splitlines() if (match := _FIELD.fullmatch(line)) and match[1] == "要求識別子"
    }
    return next(iter(matches)) if len(matches) == 1 and matches <= path_ids else None


_CLASSIFICATION_DELIMITERS = frozenset("。（(:： 、,")


def _classification_name(value: str, names: tuple[str, ...]) -> str:
    text = value.strip().strip("`")
    for name in names:
        if text.endswith(name):
            return name
        if text.startswith(name) and (len(text) == len(name) or text[len(name)] in _CLASSIFICATION_DELIMITERS):
            return name
    return "区分なし"


def _classifications(fields: dict[str, str], names: tuple[str, ...]) -> Counter[str]:
    values = fields.get("区分", "").splitlines()
    counts = Counter(_classification_name(value, names) for value in values)
    unresolved = fields.get("未解決指摘", "")
    if unresolved.isascii() and unresolved.isdigit():
        counts["区分なし"] += max(0, int(unresolved) - len(values))
    return counts


def second_exclusion(findings: Counter[str]) -> str | None:
    present = +findings
    return "要求追加" if present and set(present) == {"要求追加"} else None


def period(collected: _Collected, since: datetime, until: datetime) -> dict[str, Any]:
    names = CLASSIFICATIONS
    counts = dict.fromkeys(("passed", "failed", "first_pass", "no_second", "missing_path", "unassigned"), 0)
    excluded: Counter[str] = Counter()
    path_identities: dict[tuple[str, str], set[str]] = defaultdict(set)
    series_ids: dict[str, set[str]] = defaultdict(set)
    observations: list[tuple[_Receipt, list[tuple[str, str | None, str, dict[str, str]]], bool]] = []
    for receipt in collected.receipts:
        if collected.roles.get(receipt.session) != _DRAFT_ROLE:
            continue
        series = collected.series[receipt.session]
        rows = []
        judged = 0
        for fields in receipt.judgments:
            verdict = fields.get("判定")
            # 原稿の版の往復を数える集計のため、原稿のない方針段階と投入不要段階の判定は対象外とする。pyfltr: allow-comment
            if fields.get("確認段階") != "本文" or verdict not in {"合格", "修正要"}:
                continue
            judged += 1
            path = fields.get("対象資料", "")
            if not path or path == "なし":
                counts["missing_path"] += int(since <= receipt.timestamp <= until)
                continue
            identity = fields.get("要求識別子")
            rows.append((path, identity, verdict, fields))
            if identity:
                path_identities[series, path].add(identity)
                series_ids[series].add(identity)
        if judged:
            observations.append((receipt, rows, judged == 1))
    tracks = defaultdict(list)
    previous_single_failure: dict[str, tuple[datetime, str]] = {}
    for receipt, rows, single in observations:
        series = collected.series[receipt.session]
        requested = _latest_request(collected, receipt)
        prompt = (requested.prompt or "") if requested is not None else ""
        params = _request_fields(prompt)
        named_rejudgment = params.get("instruction") == "再判定せよ"
        previous = previous_single_failure.pop(receipt.session, None)
        candidates = [
            identity or _request_identity(prompt, params, path, path_identities[series, path], series_ids[series])
            for path, identity, _, _ in rows
        ]
        claims = Counter(candidates)
        for (path, identity, verdict, fields), candidate in zip(rows, candidates, strict=True):
            path_ids = path_identities[series, path]
            first_path = path
            if not identity:
                if candidate is not None and claims[candidate] > 1:
                    counts["unassigned"] += int(since <= receipt.timestamp <= until)
                    continue
                identity = candidate
                selected = params.get("要求識別子")
                draft = params.get("原稿")
                if identity is None and named_rejudgment:
                    if (
                        isinstance(selected, str)
                        and isinstance(draft, str)
                        and single
                        and not path_ids
                        and (series, selected, None) in tracks
                    ):
                        identity = selected
                    elif (
                        selected is None
                        and draft == path
                        and single
                        and not path_ids
                        and previous is not None
                        and requested is not None
                        and previous[0] < requested.timestamp
                    ):
                        first_path = previous[1]
                    elif selected is not None or (not path_ids and (series, None, path) not in tracks):
                        counts["unassigned"] += int(since <= receipt.timestamp <= until)
                        continue
                if identity is None:
                    if len(path_ids) > 1:
                        counts["unassigned"] += int(since <= receipt.timestamp <= until)
                        continue
                    identity = next(iter(path_ids), None)
            key = (series, identity, None if identity else first_path)
            tracks[key].append((receipt.timestamp, receipt.order, verdict, fields))
            if single and not identity and verdict == "修正要":
                previous_single_failure[receipt.session] = (receipt.timestamp, first_path)
    classifications: Counter[str] = Counter()
    for track in tracks.values():
        track.sort(key=lambda row: row[:3])
        first, _, verdict, _ = track[0]
        if not since <= first <= until:
            continue
        if verdict == "合格":
            counts["first_pass"] += 1
        elif len(track) < 2:
            counts["no_second"] += 1
        else:
            findings = _classifications(track[1][3], names)
            classifications.update(findings)
            reason = second_exclusion(findings) if track[1][2] != "合格" else None
            if reason is not None:
                excluded[reason] += 1
                continue
            counts["passed" if track[1][2] == "合格" else "failed"] += 1
    denominator = counts["passed"] + counts["failed"]
    return {
        **counts,
        "pass_rate": counts["passed"] / denominator if denominator else "判定不能",
        "second_classifications": {name: classifications[name] for name in names},
        "excluded": {"要求追加": excluded["要求追加"]},
    }
