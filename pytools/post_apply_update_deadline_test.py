import dataclasses
import functools
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from pytools import post_apply
from pytools._internal import (
    common,
    post_apply_outcome,
    setup_agy_cli,
    setup_claude_cli,
    setup_codex_cli,
    setup_git_windows,
    setup_herdr_cli,
)
from pytools._internal.post_apply_test_helpers import _isolate_sync_report as _isolate_sync_report
from pytools._internal.post_apply_test_helpers import _isolate_update_log as _isolate_update_log
from pytools._internal.post_apply_test_helpers import _make_step


@pytest.mark.real_host
@pytest.mark.parametrize("usable", [True, False])
def test_endless_update_is_postponed_after_every_required_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], usable: bool
) -> None:
    calls: list[str] = []
    updates: list[str] = []
    steps = []
    advanced = [0.0]
    codex_started = threading.Event()

    def endless_update(target: str) -> post_apply_outcome.PostApplyOutcome:
        if target == "Codex CLI":
            limit = common.current_deadline()
            assert limit is not None and limit > time.monotonic() + 500
            advanced[0] = limit - time.monotonic() - 0.8
            codex_started.set()
        assert codex_started.wait(30)
        common.run_subprocess([sys.executable, "-c", "import time; time.sleep(600)"], timeout=None)
        return pytest.fail("期限で止まらなかった")

    for step in post_apply.DEFAULT_STEPS:
        if isinstance(step.run, functools.partial):
            spec = step.run.args[0]
            updates.append(spec.target)
            spec = post_apply._Update(  # noqa: SLF001
                spec.target, functools.partial(endless_update, spec.target), lambda: True, lambda: usable
            )
            run = functools.partial(step.run.func, spec)
        else:
            run = _make_step(step.name, calls)
        steps.append(dataclasses.replace(step, run=run, platforms=(), host_resources=False))
    monkeypatch.setattr(post_apply, "DEFAULT_STEPS", steps)
    margin = post_apply._AFTER_UPDATES_SECONDS  # noqa: SLF001
    monkeypatch.setenv("UPDATE_DOTFILES_STAGE_DEADLINE", str(time.time() + margin + 600))
    shared_deadline = post_apply._update_deadline()  # noqa: SLF001
    monkeypatch.setattr(post_apply, "_update_deadline", lambda: shared_deadline)
    monkeypatch.setattr(common, "time", types.SimpleNamespace(monotonic=lambda: time.monotonic() + advanced[0]))

    with pytest.raises(SystemExit) as ended:
        post_apply.main(runner=post_apply.run)

    assert set(calls) == {step.name for step in steps if not isinstance(step.run, functools.partial)}
    captured = capsys.readouterr()
    shown = captured.out + captured.err
    assert ended.value.code == (0 if usable else 1)
    failed = [] if usable else [target for target in updates if f"{target}を使えることを確かめられない" in shown]
    postponed = [target for target in updates if target not in failed]
    assert f"更新を見送ったツール: {'、'.join(postponed)}。" in shown
    assert "次回の`update-dotfiles`で更新する" in shown
    assert shown.count("上の秒数は打ち切るまでの時間") == len(postponed)
    if not usable:
        assert "Codex CLI" in failed
        assert not {"miseとmiseが管理するツール", "Git for Windows"} & set(failed)


def _run_after_deadline(monkeypatch: pytest.MonkeyPatch, platform: str) -> set[str]:
    monkeypatch.setenv("UPDATE_DOTFILES_STAGE_DEADLINE", str(time.time()))
    steps = [
        step
        for step in post_apply.DEFAULT_STEPS
        if isinstance(step.run, functools.partial) and (not step.platforms or platform in step.platforms)
    ]
    return {name for step in steps if (name := step.run().postponed) is not None}


def test_only_installed_tools_of_the_platform_are_shown_as_postponed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def run_subprocess(command: list[str], **_kwargs: object) -> None:
        common.check_deadline()
        pytest.fail(f"期限の後に起動した: {command}")

    monkeypatch.setattr(common, "run_subprocess", run_subprocess)
    monkeypatch.setattr(post_apply.setup_mise, "find_mise_binary", lambda: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for module in (setup_codex_cli, setup_claude_cli, setup_herdr_cli, setup_agy_cli, setup_git_windows):
        monkeypatch.setattr(module, "is_installed", lambda: False)
    steps = post_apply.DEFAULT_STEPS
    monkeypatch.setattr(post_apply, "DEFAULT_STEPS", [_with_current_checks(step) for step in steps])
    assert _run_after_deadline(monkeypatch, "win32") == set()

    for module in (setup_codex_cli, setup_agy_cli, setup_git_windows):
        monkeypatch.setattr(module, "is_installed", lambda: True)
    monkeypatch.setattr(post_apply, "DEFAULT_STEPS", [_with_current_checks(step) for step in steps])
    assert _run_after_deadline(monkeypatch, "linux") == {"Codex CLI"}
    assert _run_after_deadline(monkeypatch, "win32") == {"Codex CLI", "Antigravity CLI", "Git for Windows"}


def _with_current_checks(step: post_apply._StepSpec) -> post_apply._StepSpec:  # noqa: SLF001
    if not isinstance(step.run, functools.partial):
        return step
    spec = step.run.args[0]
    is_installed = sys.modules[spec.is_installed.__module__].is_installed
    return dataclasses.replace(
        step,
        run=functools.partial(step.run.func, dataclasses.replace(spec, is_installed=is_installed, postponed_notices=tuple)),
    )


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


def test_updates_without_shared_resources_run_together(monkeypatch: pytest.MonkeyPatch) -> None:
    together = threading.Barrier(4, timeout=30)
    finished: list[str] = []

    def update(target: str) -> post_apply_outcome.PostApplyOutcome:
        if target == "miseとmiseが管理するツール":
            assert "Codex CLI" in finished
        elif target != "Git for Windows":
            together.wait()
        finished.append(target)
        return post_apply_outcome.PostApplyOutcome()

    steps = []
    for step in post_apply.DEFAULT_STEPS:
        if isinstance(step.run, functools.partial):
            target = step.run.args[0].target
            spec = post_apply._Update(target, functools.partial(update, target), lambda: True, lambda: True)  # noqa: SLF001
            run = functools.partial(step.run.func, spec)
        else:
            run = _make_step(step.name, [])
        steps.append(dataclasses.replace(step, run=run, platforms=(), host_resources=False))

    results, _ = post_apply.run(steps)

    assert not [result.reason for result in results if not result.ok]
    assert finished[-1] == "Git for Windows"
