"""枠がないと、並行するレーンの総当たり試験が何本でも重なる（2026年12月23日、8コアのホストで1.6コア）。
pyfltr: allow-comment(判断の理由)
"""

import contextlib
import os

import pytest

from agent_toolkit._common import delegated_session, short_pytest, slot_wait_notice

SHARED_PLUGIN = "agent_toolkit._testing.pytest_plugin"
_HELD = pytest.StashKey[bool]()


def pytest_configure(config: pytest.Config) -> None:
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
            priority=delegated_session.slot_priority(os.environ),
            directory=short_pytest.exhaustive_lock_dir(),
        )
    )
