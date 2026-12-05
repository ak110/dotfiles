"""atk agent parserの契約を検証する。"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import commands as _agents
from agent_toolkit._atk import worktree_stash as _worktree_stash
from agent_toolkit._atk.managed_temp import auto_sweep, sweep
from agent_toolkit._testing import isolation
from agent_toolkit._testing.atk_support import _FIXED_DT, _isolate_agent_and_managed_temp_environment

__all__ = ["_isolate_agent_and_managed_temp_environment"]


class TestWorktreeStashDispatch:
    def test_worktree_stash_dispatch_receives_private_notes(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        received: dict[str, object] = {}

        def fake_dispatch(
            args: object,
            *,
            command_dest: str,
            private_notes: pathlib.Path,
        ) -> int:
            received.update(args=args, command_dest=command_dest, private_notes=private_notes)
            return 0

        monkeypatch.setattr(_worktree_stash, "dispatch", fake_dispatch)
        private_notes = tmp_path / "private-notes"
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(private_notes))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["worktree-stash", "save", "--label=test"], home=tmp_path)

        assert exc_info.value.code == 0
        assert received["command_dest"] == "worktree_stash_subcommand"
        assert received["private_notes"] == private_notes


class TestAgentsWaitParser:
    def test_accepts_no_arguments(self) -> None:
        """待機対象と待機上限の入力を持たない。"""
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        args = parser.parse_args(["agents", "wait"])
        assert args.command == "agents"
        assert args.agents_subcommand == "wait"
        assert not hasattr(args, "timeout")
        assert not hasattr(args, "session_id")

    @pytest.mark.parametrize(
        "argv",
        [
            ["agents", "wait", "session-1"],
            ["agents", "wait", "session-1", "--timeout=0"],
            ["agents", "wait", "--timeout=12"],
        ],
    )
    def test_rejects_wait_target_arguments(self, argv: list[str]) -> None:
        """撤去した待機対象の指定を拒否する。"""
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(argv)
        assert exc_info.value.code == 2

    def test_publishes_only_one_wait_subcommand(self) -> None:
        """待機を`agents wait`だけで公開する。"""
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        command_action = next(
            action
            for action in parser._actions  # pylint: disable=protected-access  # noqa: SLF001
            if action.dest == "command"
        )
        assert command_action.choices is not None
        command_choices = dict(command_action.choices)
        assert "agents-wait" not in command_choices
        agents_parser = command_choices["agents"]
        agents_action = next(
            action
            for action in agents_parser._actions  # pylint: disable=protected-access  # noqa: SLF001
            if action.dest == "agents_subcommand"
        )
        assert agents_action.choices is not None
        assert "wait" in agents_action.choices


class TestAgentsExitSessionParser:
    def test_accepts_no_arguments(self) -> None:
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        args = parser.parse_args(["agents-exit-session"])
        assert args.command == "agents-exit-session"

    def test_rejects_target_argument(self) -> None:
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["agents-exit-session", "123"])
        assert exc_info.value.code == 2


class TestAutomaticSweepBeforeDispatch:
    def test_requests_background_sweep_before_dispatch(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls: list[object] = []

        def dispatch_agents(_argument: object) -> int:
            calls.append("dispatch")
            return 0

        monkeypatch.setattr(auto_sweep, "schedule", calls.append)
        monkeypatch.setattr(_agents, "dispatch", dispatch_agents)
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["agents", "wait"], home=tmp_path, now=_FIXED_DT)
        assert exc_info.value.code == 0
        assert calls == [_FIXED_DT, "dispatch"]

    def test_sweep_worker_start_failure_warns_without_blocking_dispatch(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def fail() -> None:
            raise OSError("起動の失敗")

        monkeypatch.setattr(sweep, "automatic_sweep_status", lambda _now: (True, False))
        monkeypatch.setattr(auto_sweep, "_start_worker", fail)
        isolation.allow_automatic_sweep(monkeypatch)
        monkeypatch.setattr(_agents, "dispatch", lambda _argument: 0)
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["agents", "wait"], home=tmp_path, now=_FIXED_DT)
        assert exc_info.value.code == 0
        assert "自動掃引を起動できなかった" in capsys.readouterr().err
