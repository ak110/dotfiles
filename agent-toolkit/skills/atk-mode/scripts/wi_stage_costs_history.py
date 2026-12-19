"""監査表のために、応答がすべて期間より前の記録から必要な行だけを読む。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import json
import pathlib
import re

from agent_toolkit._common import session_cost
from agent_toolkit._common.agy_records import normalize_entries
from agent_toolkit._common.session_record_data import _Record

_ASSISTANT = re.compile(rb'"type"\s*:\s*"assistant"')


def historical_records(path: pathlib.Path, runtime: str, since: datetime.datetime, *, lane: bool) -> list[_Record] | None:
    """費用の候補行を調べ、期間内や時刻不明の応答があれば、按分と重複判定のため全履歴の読取に戻す。

    作成時刻が分からない担当では応答がないと欠測になるため、期間外の応答も1件残す。
    レーンの統合とWIへの言及は、費用の帰属を決めるのに使う。
    pyfltr: allow-comment
    """
    result = []
    sampled = False
    try:
        with path.open("rb") as stream:
            for number, raw in enumerate(stream, 1):
                if not raw.startswith(b"{") or not raw.rstrip().endswith(b"}"):
                    return None
                if runtime == "codex":
                    response = b'"token_count"' in raw
                elif runtime == "claude":
                    response = b'"assistant"' in raw and _ASSISTANT.search(raw) is not None
                else:
                    response = b"input_tokens" in raw or b"output_tokens" in raw
                event = lane and runtime != "agy" and (b"integrated" in raw or b"finalized" in raw)
                mention = lane and runtime != "agy" and b".md" in raw
                if not (response or event or mention):
                    continue
                entry = json.loads(raw) if response or event else {}
                if response:
                    if runtime == "agy":
                        entry = normalize_entries([entry])[0]
                    if runtime != "agy":
                        stamp = entry.get("timestamp")
                        if (
                            not isinstance(stamp, str)
                            or not stamp.endswith("Z")
                            or datetime.datetime.fromisoformat(stamp) >= since
                        ):
                            return None
                    if not sampled or runtime == "agy":
                        price = next(session_cost.response_prices(runtime, [entry]), None)
                        if price and (price.moment is None or price.moment >= since):
                            return None
                        if price and not sampled:
                            sampled = True
                            result.append(_Record(number, raw.decode(), entry))
                            continue
                if event or mention:
                    result.append(_Record(number, raw.decode(), entry if event else {}))
    except OSError, ValueError:
        return None
    return result
