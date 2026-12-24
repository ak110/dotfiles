"""pytest-timeoutは試験ごとの`pytest.mark.timeout`を、`--timeout`や環境変数`PYTEST_TIMEOUT`より優先する。
pyfltr: allow-comment(外部制約)
"""

import os
import re
from collections.abc import Mapping

import pytest

from agent_toolkit._common import delegated_session as _delegated_session

LANE_PYTEST_TIMEOUT = "60"
"""負荷の高いホストで正常な試験が既定の10秒に届くのを避ける。 pyfltr: allow-comment(判断の理由)"""

_BROWSER_SELECTION = re.compile(r"(?<!not )\bbrowser\b")


def environment_timeout(config: pytest.Config) -> float | None:
    value = config.getoption("timeout", default=None)
    if value is None:
        value = os.environ.get("PYTEST_TIMEOUT") or None
    return None if value is None else float(value)


def apply_lane_default(config: pytest.Config, environ: Mapping[str, str] = os.environ) -> None:
    if config.getoption("timeout", default=None) is not None or environ.get("PYTEST_TIMEOUT"):
        return
    in_conversation = _delegated_session.is_delegated(environ) or bool(
        _delegated_session.current_conversation_session_id(environ)
    )
    if in_conversation or _BROWSER_SELECTION.search(config.getoption("markexpr", default="") or ""):
        config.option.timeout = float(LANE_PYTEST_TIMEOUT)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    floor = environment_timeout(config)
    if not floor:
        return
    for item in items:
        marker = item.get_closest_marker("timeout")
        if marker is None:
            continue
        timeout = marker.args[0] if marker.args else marker.kwargs.get("timeout")
        if not timeout or float(timeout) >= floor:
            continue
        kwargs = {key: value for key, value in marker.kwargs.items() if key != "timeout"}
        item.add_marker(pytest.mark.timeout(floor, *marker.args[1:], **kwargs), append=False)
