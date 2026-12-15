"""Codexの全体リセットの見込みを、外部の記録（LunarWerxのCodex Reset API）から読む。  pyfltr: allow-comment

全体リセットは保存型のリセット権と別にOpenAIが対象のアカウントへ直接適用し、権利を使った直後に来ても使った権利は戻らない。
期間配分の見直し担当がリセット権を使うか温存するかを決める材料として、予測の確率と間隔の統計だけを渡す。
APIはキー不要で、取得は300秒に1回までと案内されているため、結果（失敗を含む）を状態ディレクトリに保存して300秒は使い回す。
取得できなければ`None`を返し、見直しは手元の観測だけで判断する。
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from agent_toolkit._common import usage_observation

_LOG = logging.getLogger(__name__)

SOURCE = "https://codex.lunarwerx.com/"
_API = "https://codex.lunarwerx.com/api/v1"
_TIMEOUT_SECONDS = 10
_REUSE_SECONDS = 300
_USER_AGENT = "agent-toolkit-allocation-review"
_CACHE_NAME = "codex-global-resets.json"


def _get(path: str) -> dict[str, Any]:
    request = urllib.request.Request(f"{_API}{path}", headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:  # noqa: S310  # 取得先は固定のhttpsのURLに限る。
        value = json.loads(response.read())
    if not isinstance(value, dict):
        raise ValueError("応答がJSONのオブジェクトではない")
    return value


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _probability(value: Any) -> dict[str, float] | None:
    if not isinstance(value, dict):
        return None
    result = {key: number for key in ("hours", "probability", "low", "high") if (number := _number(value.get(key))) is not None}
    return result or None


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _summary(forecast: dict[str, Any], stats: dict[str, Any]) -> dict[str, Any]:
    comparisons = forecast.get("comparisons")
    without = comparisons.get("withoutHints") if isinstance(comparisons, dict) else None
    gaps = _object(stats.get("gaps"))
    banked = _object(stats.get("banked"))
    return {
        "source": SOURCE,
        "generated_at": _text(forecast.get("generatedAt")),
        "last_reset_at": _text(forecast.get("lastResetAt")),
        "next_24_hours": _probability(forecast.get("next24Hours")),
        "near_term": _probability(forecast.get("nearTerm")),
        "without_hints": {
            "six_hours": _number(without.get("sixHours")),
            "twenty_four_hours": _number(without.get("twentyFourHours")),
        }
        if isinstance(without, dict)
        else None,
        "recent_median_gap_days": _number(gaps.get("recentMedianDays")),
        "recent_mean_gap_days": _number(gaps.get("recentMeanDays")),
        "resets_last_30_days": _number(stats.get("resetsLast30Days")),
        "banked_count": _number(banked.get("count")),
        "banked_last_at": _text(banked.get("lastAt")),
    }


def _cache_path() -> Path:
    return usage_observation.state_dir() / _CACHE_NAME


def _cached(now: float) -> tuple[bool, dict[str, Any] | None]:
    try:
        saved = json.loads(_cache_path().read_text(encoding="utf-8"))
    except OSError, ValueError:
        return False, None
    fetched_at = _number(saved.get("fetched_at")) if isinstance(saved, dict) else None
    if fetched_at is None or not 0 <= now - fetched_at < _REUSE_SECONDS:
        return False, None
    value = saved.get("value")
    return True, value if isinstance(value, dict) else None


def _save(now: float, value: dict[str, Any] | None) -> None:
    path = _cache_path()
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps({"fetched_at": now, "value": value}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError as error:
        _LOG.warning("Codexの全体リセットの予測を保存できない: %s", type(error).__name__)
        temporary.unlink(missing_ok=True)


def read(*, now: float | None = None) -> dict[str, Any] | None:
    """全体リセットの予測と間隔の統計を返す。取得できなければ`None`。  pyfltr: allow-comment

    予測は24時間と直近数時間の確率と、予告を除いた確率である。
    確率と記録は権利の配布（枠を戻さない）も含むため、枠を戻す全体リセットの確率の上限として読む。
    """
    current = time.time() if now is None else now
    hit, value = _cached(current)
    if hit:
        return value
    try:
        value = _summary(_get("/forecast"), _get("/stats"))
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException) as error:
        _LOG.warning("Codexの全体リセットの予測を取得できない: %s", type(error).__name__)
        value = None
    _save(current, value)
    return value
