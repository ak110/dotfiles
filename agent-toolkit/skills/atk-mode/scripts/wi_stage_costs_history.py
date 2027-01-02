from __future__ import annotations

import datetime
import json
import pathlib
import re

from agent_toolkit._common import session_cost
from agent_toolkit._common.agy_records import normalize_entries
from agent_toolkit._common.record_operations import may_be_token_count
from agent_toolkit._common.session_record_data import _Record

_ASSISTANT = re.compile(rb'"type"\s*:\s*"assistant"')


def historical_records(path: pathlib.Path, runtime: str, since: datetime.datetime, *, lane: bool) -> list[_Record] | None:
    result = []
    sampled = False
    try:
        with path.open("rb") as stream:
            for number, raw in enumerate(stream, 1):
                if not raw.startswith(b"{") or not raw.rstrip().endswith(b"}"):
                    return None
                if runtime == "codex":
                    response = may_be_token_count(raw)
                elif runtime == "claude":
                    response = b'"assistant"' in raw and _ASSISTANT.search(raw) is not None
                else:
                    response = b"input_tokens" in raw or b"output_tokens" in raw
                event = (
                    lane
                    and runtime != "agy"
                    and any(
                        word in raw for word in (b"integrated", b"finalized", b"submitted", b"compacted", b"compact_boundary")
                    )
                )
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
                        if (price or session_cost.has_zero_cost_synthetic_responses(runtime, [entry])) and not sampled:
                            sampled = True
                            result.append(_Record(number, raw.decode(), entry))
                            continue
                if event or mention:
                    result.append(_Record(number, raw.decode(), entry if event else {}))
    except OSError, ValueError:
        return None
    return result
