"""SDKが省く利用枠情報を、同じ会話・同じ再試行のCLI記録から解決する。"""

from __future__ import annotations

import datetime
import json
import logging
from typing import Any

from agent_toolkit._common import claude_usage_limit, session_record_paths

_LOG = logging.getLogger("agent-toolkit.agents-server.claude")


def _recorded_limit(event: dict[str, Any], *, lower_bound: datetime.datetime) -> claude_usage_limit.UsageLimitState | None:
    timestamp = event.get("timestamp")
    if not isinstance(timestamp, str):
        return None
    try:
        observed_at = datetime.datetime.fromisoformat(timestamp)
        if observed_at.tzinfo is None or observed_at < lower_bound:
            return None
    except ValueError:
        return None
    error = event.get("error")
    limits = error.get("rateLimits") if isinstance(error, dict) else None
    if not isinstance(limits, dict):
        return None
    return claude_usage_limit.from_info({**limits, "status": "rejected"})


def retry_usage_limit(session_id: str, retry: dict[str, Any], *, started_at: str) -> claude_usage_limit.UsageLimitState | None:
    """CLIの現在の再試行と対応した429の利用枠だけを返す。対応不能なら推定しない。

    Claude Code 2.1.309の`u2`は`system/api_error`へ`error.rateLimits`を記録し、SDK向けの
    `api_retry`への変換で利用枠情報を除く。attempt・上限回数・待機時間・HTTP状態を同じ変換で対応付ける。
    再起動前の拒否と、正常応答より前に記録された古い拒否は回復の根拠へ使わない。
    """
    if retry.get("error_status") != 429:
        return None
    matched: claude_usage_limit.UsageLimitState | None = None
    initial_delay = retry.get("retry_delay_ms")
    try:
        lower_bound = datetime.datetime.fromisoformat(started_at)
        record = session_record_paths.find_session_record(session_id)
        if record is None or record.engine != "claude" or len(record.paths) != 1:
            return None
        with record.paths[0].open(encoding="utf-8") as lines:
            for line in lines:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "assistant":
                    matched = None
                if event.get("type") != "system" or event.get("subtype") != "api_error":
                    continue
                error = event.get("error")
                if (
                    not isinstance(error, dict)
                    or error.get("status") != 429
                    or event.get("retryAttempt") != retry.get("attempt")
                    or event.get("maxRetries") != retry.get("max_retries")
                ):
                    matched = None
                    continue
                limit = _recorded_limit(event, lower_bound=lower_bound)
                delay = event.get("retryInMs")
                if delay == initial_delay:
                    matched = limit
                elif (
                    matched != limit
                    or not isinstance(delay, int)
                    or not isinstance(initial_delay, int)
                    or not 0 <= delay < initial_delay
                ):
                    matched = None
    except (OSError, UnicodeError) as exc:
        _LOG.debug("claude_retry_record_unavailable session_id=%s error_type=%s", session_id, type(exc).__name__)
        return None
    except ValueError:
        return None
    return matched
