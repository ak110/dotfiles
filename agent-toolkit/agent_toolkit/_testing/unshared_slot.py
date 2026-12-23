"""共通pytestプラグインを読まない実行を、ホスト全体で1つずつ動かす。

網羅検査は、共有実行枠を長く占有しないよう`-o addopts=''`で共通プラグインを外して起動する。
枠がないと、並行するレーンの網羅検査が何本でも重なる（2026年12月23日、8コアのホストで1.6コア）。
`conftest.py`から登録し、起動の指定によらず自動で並ばせる。

pyfltr: allow-comment
"""

import contextlib
import os

import pytest

from agent_toolkit._common import delegated_session, short_pytest, slot_wait_notice
from agent_toolkit._testing import resource_diagnostics

SHARED_PLUGIN = "agent_toolkit._testing.pytest_plugin"
_HELD = pytest.StashKey[bool]()


def pytest_configure(config: pytest.Config) -> None:
    """2つの`conftest.py`から呼ばれても、枠は1回だけ取る。  pyfltr: allow-comment

    共通プラグインがある実行は、そのプラグインが枠を選ぶ。枠を持つ検証の中の入れ子の実行は、その枠の中で動く。
    """
    if (
        config.stash.get(_HELD, False)
        or hasattr(config, "workerinput")
        or config.option.collectonly
        or config.pluginmanager.hasplugin(SHARED_PLUGIN)
        or short_pytest.ancestor_slot_directory() is not None
    ):
        return
    config.stash[_HELD] = True
    stack = contextlib.ExitStack()
    config.add_cleanup(stack.close)
    stack.enter_context(
        short_pytest.hold(
            label="pytest",
            on_wait=slot_wait_notice.notifier("pytest", "試験を実行する", "待機時間は試験の処理時間に含まれない"),
            should_abort=resource_diagnostics.slot_wait_probe(),
            priority=delegated_session.slot_priority(os.environ),
            directory=short_pytest.exhaustive_lock_dir(),
        )
    )
