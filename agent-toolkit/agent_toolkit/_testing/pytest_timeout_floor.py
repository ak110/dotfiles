"""環境が指定したハングの打ち切りを、試験ごとの`timeout`の下限にする。

pytest-timeoutは試験ごとの`pytest.mark.timeout`を、`--timeout`や環境変数`PYTEST_TIMEOUT`より優先する。
試験ごとの指定は手元の既定（`pyproject.toml`の`timeout`）を超える所要に合わせて決めるため、
遅い環境（CIの共有ランナーなど）が延ばした打ち切りより短いと、その環境でだけ正常な試験が時間切れになる。
環境の指定がある時は、それより短い試験ごとの指定をその値まで引き上げ、長い指定はそのまま使う。
手元の既定は設定ファイルの値で、環境の指定ではないため、既定より短い試験ごとの指定は手元でそのまま使われる。
0とNoneは打ち切りを無効にする明示の指定であり、下限を当てない。

pyfltr: allow-comment
"""

import os
import re

import pytest

LANE_PYTEST_TIMEOUT = "60"
"""レーンと統合時検証の打ち切り（秒）。負荷の高いホストで正常な試験が既定の10秒に届くのを避ける。  pyfltr: allow-comment"""

_BROWSER_SELECTION = re.compile(r"(?<!not )\bbrowser\b")


def environment_timeout(config: pytest.Config) -> float | None:
    value = config.getoption("timeout", default=None)
    if value is None:
        value = os.environ.get("PYTEST_TIMEOUT") or None
    return None if value is None else float(value)


def apply_browser_default(config: pytest.Config) -> None:
    """`-m browser`の実行で、環境の指定が無ければ打ち切りを`LANE_PYTEST_TIMEOUT`にする。  pyfltr: allow-comment"""
    if config.getoption("timeout", default=None) is not None or os.environ.get("PYTEST_TIMEOUT"):
        return
    if _BROWSER_SELECTION.search(config.getoption("markexpr", default="") or ""):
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
