"""期間の集計が読む会話ごとの値を、実行をまたいで残す。

開始と終了は実行のたびにずれるため、期間の結果でなく、会話ごとの読み取り結果を残す。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import base64
import dataclasses
import datetime
import hashlib
import json
import pathlib
import pickle
import zlib
from collections.abc import Collection, Iterator
from typing import Any, NamedTuple

from agent_toolkit._atk.lane_records import FINALIZED_TREATMENTS
from agent_toolkit._common import derived_index, effort
from wi_stage_costs_records import ReadRequest, RecordFiles, _read_files, _record_files, _RecordSources, _Usage, read_many

_DETAILED = datetime.timedelta(days=1)
"""応答ごとの値を残す長さ。定期の点検（`skills/process-loop/references/upkeep.md`）が集計する24時間に合わせる。
pyfltr: allow-comment(連動先)
"""

_UNRELATED = frozenset(
    {
        "agent_toolkit._agents_server.peer_sessions",
        "agent_toolkit._atk.lane_records",
        "agent_toolkit._common.agents_db",
        "agent_toolkit._common.background_priority",
        "agent_toolkit._common.effort",
        "agent_toolkit._common.renamed_fields",
        "agent_toolkit._common.session_record_paths",
        "session_evidence_extract",
        "session_evidence_records",
        "session_evidence_unit_costs",
    }
)
"""記録の所在や登録簿を扱うだけで、1つの会話の記録から読む値を変えないモジュール。値を変える定数は`_code`へ別に入れる。
含めると、関係のない更新のたびに全部の会話を読み直す。 pyfltr: allow-comment(判断の理由)
"""


class _Entry(NamedTuple):
    usage: _Usage
    valid_from: float
    """これより前に始まる期間では、読み取りで省いた応答が要る。 pyfltr: allow-comment(判断の理由)"""
    saved: str | None = None


def _code() -> str:
    own = derived_index.code_version(
        _Usage.__module__, script_root=pathlib.Path(__file__).parent, executable_only=True, unrelated=_UNRELATED
    )
    return json.dumps([own, sorted(FINALIZED_TREATMENTS), sorted(effort.ORDER)])


def _identity(files: RecordFiles, *flags: bool) -> list[int]:
    engine, paths, subagents = files
    names = [str(path) for path in (*paths, *subagents)]
    stamps = [derived_index.identity(path.stat()) for path in (*paths, *subagents)]
    digest = hashlib.sha256(json.dumps([engine, len(paths), names, stamps, flags]).encode()).digest()
    return [int.from_bytes(digest[:8]), max(mtime for _, mtime, _ in stamps), sum(size for _, _, size in stamps)]


def _decode(values: list[Any], since: datetime.datetime) -> _Entry:
    valid_from, saved = values
    if valid_from > since.timestamp():
        raise ValueError("省いた応答が期間に入る")
    try:
        usage = pickle.loads(zlib.decompress(base64.b64decode(saved)))  # noqa: S301  # 自分が状態ディレクトリへ書いた値だけを読む
    except (pickle.UnpicklingError, zlib.error, AttributeError, EOFError, ImportError, IndexError) as error:
        raise ValueError("索引の値を読めない") from error
    return _Entry(usage, valid_from, saved)


def _encode(entry: _Entry, detailed_from: datetime.datetime | None) -> list[Any]:
    usage, valid_from, saved = entry
    moments = [response.moment for response, _, _, _ in usage.responses]
    # 時刻のない応答は、どの期間でも欠測として数えるため残す。 pyfltr: allow-comment(判断の理由)
    if detailed_from and len(moments) > 1 and all(moment is not None and moment < detailed_from for moment in moments):
        response, nested, _, _ = usage.responses[0]
        usage = dataclasses.replace(
            usage, responses=[(response, nested, {}, {})], turns=[], points=[], rereads=[], tables=set()
        )
        valid_from, saved = max(valid_from, detailed_from.timestamp()), None
    if saved is None:
        saved = base64.b64encode(zlib.compress(pickle.dumps(usage), 1)).decode("ascii")
    return [valid_from, saved]


def load_records(
    homes: _RecordSources, cache: dict[str, _Usage], sessions: set[str], *, name: str, retained: Collection[str] = ()
) -> None:
    """`retained`は、今回の期間では使わず、索引にあれば残す会話。 pyfltr: allow-comment(判断の理由)"""
    since = homes.table_since
    ids = sorted(sessions - cache.keys())
    if since is None:
        cache.update(zip(ids, read_many([_request(sid, homes, None) for sid in ids]), strict=True))
        return
    detailed_from = since if homes.detailed else min(since, datetime.datetime.now(datetime.UTC) - _DETAILED)
    requests: dict[str, ReadRequest] = {}
    listed = []
    for sid in (*ids, *sorted(set(retained) - sessions)):
        request = _request(sid, homes, detailed_from)
        files, _, *flags = request
        try:
            listed.append((sid, files[1][0], _identity(files, *flags)))
        except IndexError, OSError:
            if sid in sessions:
                cache[sid] = _read_files(*request)
            continue
        if sid in sessions:
            requests[sid] = request
    reading: Iterator[_Usage] = iter(())

    def prepare(keys: list[str]) -> None:
        nonlocal reading
        reading = read_many([requests[key] for key in keys if key in requests])

    def derive(key: str, _path: pathlib.Path) -> _Entry | None:
        if key not in requests:
            return None
        usage = next(reading)
        if usage.unread:
            cache[key] = usage
            return None
        return _Entry(usage, detailed_from.timestamp())

    roots = hashlib.sha256(json.dumps([str(homes.codex), str(homes.claude)]).encode()).hexdigest()[:32]
    entries = derived_index.refreshed(
        homes.state / "session-review" / "wi-stage-costs" / f"{roots}-{homes.index_prefix}{name}.json",
        _code(),
        listed,
        derive,
        lambda entry: _encode(entry, None if homes.detailed else detailed_from),
        lambda values: _decode(values, since),
        prepare=prepare,
    )
    cache.update((key, entry.usage) for key, entry in entries.items() if key in requests)


def _request(session_id: str, homes: _RecordSources, since: datetime.datetime | None) -> ReadRequest:
    return (
        _record_files(session_id, homes),
        since,
        session_id in homes.lanes,
        session_id in homes.orchestrators,
        homes.detailed,
        session_id in homes.reviews,
    )
