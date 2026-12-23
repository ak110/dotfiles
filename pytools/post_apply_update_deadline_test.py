"""回線が遅い日に、導入済みのツールの更新だけを見送り、ほかの工程を終えて成功することを確かめる。  pyfltr: allow-comment"""

import dataclasses
import functools
import sys
import time
import types
from pathlib import Path

import pytest

from pytools import post_apply
from pytools._internal import common, post_apply_outcome, setup_claude_cli, setup_codex_cli, setup_herdr_cli
from pytools._internal.post_apply_test_helpers import _isolate_sync_report as _isolate_sync_report
from pytools._internal.post_apply_test_helpers import _isolate_update_log as _isolate_update_log
from pytools._internal.post_apply_test_helpers import _make_step


def _endless_update() -> post_apply_outcome.PostApplyOutcome:
    common.run_subprocess([sys.executable, "-c", "import time; time.sleep(600)"], timeout=None)
    return pytest.fail("期限で止まらなかった")


@pytest.mark.parametrize("usable", [True, False])
def test_endless_update_is_postponed_after_every_required_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], usable: bool
) -> None:
    calls: list[str] = []
    updates: list[str] = []
    steps = []
    for step in post_apply.DEFAULT_STEPS:
        if isinstance(step.run, functools.partial):
            target = step.run.args[0]
            updates.append(target)
            run = functools.partial(step.run.func, target, _endless_update, lambda: usable)
        else:
            run = _make_step(step.name, calls)
        steps.append(dataclasses.replace(step, run=run, platforms=(), host_resources=False))
    monkeypatch.setattr(post_apply, "DEFAULT_STEPS", steps)
    margin = post_apply._AFTER_UPDATES_SECONDS  # noqa: SLF001
    monkeypatch.setenv(post_apply._STAGE_DEADLINE_ENV, str(time.time() + margin + 5))  # noqa: SLF001

    with pytest.raises(SystemExit) as ended:
        post_apply.main(runner=post_apply.run)

    assert set(calls) == {step.name for step in steps if not isinstance(step.run, functools.partial)}
    captured = capsys.readouterr()
    shown = captured.out + captured.err
    assert ended.value.code == (0 if usable else 1)
    postponed = updates if usable else updates[1:]
    assert f"更新を見送ったツール: {'、'.join(postponed)}。" in shown
    assert "次回の`update-dotfiles`で更新する" in shown
    if not usable:
        assert f"{updates[0]}を使えることを確かめられない" in shown


@pytest.mark.parametrize("module", [setup_claude_cli, setup_codex_cli, setup_herdr_cli])
def test_required_step_leaves_the_update_of_an_installed_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, module: types.ModuleType
) -> None:
    updated: list[bool] = []

    def install(_client: object) -> post_apply_outcome.PostApplyOutcome:
        updated.append(True)
        return post_apply_outcome.PostApplyOutcome(changed=True)

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(module, "is_usable", lambda: True)
    monkeypatch.setattr(module, "_install", install)
    monkeypatch.setattr(module.setup_cli_common, "prepend_path", lambda _path: None)

    assert not module.run().changed
    assert not updated
    assert module.update().changed
    assert updated == [True]
