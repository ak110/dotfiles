"""pytest-timeoutは試験ごとの`pytest.mark.timeout`を、`--timeout`や環境変数`PYTEST_TIMEOUT`より優先する。
pyfltr: allow-comment(外部制約)
"""

import math
import os
import re
from collections.abc import Mapping

import pytest

from agent_toolkit._common import delegated_session as _delegated_session

LANE_PYTEST_TIMEOUT = "60"
"""負荷の高いホストで正常な試験が既定の10秒に届くのを避ける。 pyfltr: allow-comment(判断の理由)"""

CPU_LIMIT_TIMEOUT_MULTIPLIER = 3
"""`cpu_limit`が許可するCPU時間に対し、共有ランナーのI/O待ちと負荷の揺れを吸収する壁時計タイムアウトの倍率。
`cpu_limit(8.0)`の試験が既定の10秒で落ちないよう、下限を自動で引き上げる。 pyfltr: allow-comment(判断の理由)
"""

_BROWSER_SELECTION = re.compile(r"(?<!not )\bbrowser\b")


def environment_timeout(config: pytest.Config) -> float | None:
    value = config.getoption("timeout", default=None)
    if value is None:
        value = os.environ.get("PYTEST_TIMEOUT") or None
    return None if value is None else float(value)


def _has_timeout_plugin(config: pytest.Config) -> bool:
    return config.pluginmanager.hasplugin("timeout") or config.pluginmanager.hasplugin("pytest_timeout")


def _configured_timeout(config: pytest.Config) -> float | None:
    env = environment_timeout(config)
    if env is not None:
        return env
    raw = config.getini("timeout")
    return None if raw in (None, "") else float(raw)


def _cpu_limit_floor(item: pytest.Item) -> float | None:
    marker = item.get_closest_marker("cpu_limit")
    if marker is None or not marker.args:
        return None
    limit = float(marker.args[0])
    if limit <= 0:
        return None
    return float(math.ceil(limit * CPU_LIMIT_TIMEOUT_MULTIPLIER))


def apply_lane_default(config: pytest.Config, environ: Mapping[str, str] = os.environ) -> None:
    if config.getoption("timeout", default=None) is not None or environ.get("PYTEST_TIMEOUT"):
        return
    in_conversation = _delegated_session.is_delegated(environ) or bool(
        _delegated_session.current_conversation_session_id(environ)
    )
    if in_conversation or _BROWSER_SELECTION.search(config.getoption("markexpr", default="") or ""):
        config.option.timeout = float(LANE_PYTEST_TIMEOUT)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if not _has_timeout_plugin(config):
        return
    env_floor = environment_timeout(config)
    default_timeout = _configured_timeout(config)
    for item in items:
        cpu_floor = _cpu_limit_floor(item)
        marker = item.get_closest_marker("timeout")
        if marker is not None:
            timeout = marker.args[0] if marker.args else marker.kwargs.get("timeout")
            if not timeout:
                continue
            target = max(value for value in (env_floor, cpu_floor) if value is not None) if (env_floor or cpu_floor) else None
            if target is None or float(timeout) >= target:
                continue
            kwargs = {key: value for key, value in marker.kwargs.items() if key != "timeout"}
            item.add_marker(pytest.mark.timeout(target, *marker.args[1:], **kwargs), append=False)
            continue
        if cpu_floor is None:
            continue
        if default_timeout is not None and (default_timeout == 0 or cpu_floor <= default_timeout):
            continue
        item.add_marker(pytest.mark.timeout(cpu_floor), append=False)
