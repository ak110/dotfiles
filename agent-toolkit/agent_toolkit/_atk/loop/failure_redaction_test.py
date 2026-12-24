"""process-loopが保存・表示する失敗の理由に、外部の出力が含む秘匿値が残らないこと。  pyfltr: allow-comment

秘匿値は架空の値で、形だけを本物に合わせる（GitHubのトークンと、名前付きの値）。
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import typing

import pytest

from agent_toolkit._atk.loop import (
    boot_state,
    children,
    dotfiles_update,
    launches,
    periodic_commands,
    supervisor_budget,
    supervisor_inbox,
    supervisor_records,
    supervisor_streaks,
)
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_commands_test import _DUE
from agent_toolkit._atk.loop.supervisor_commands_test import _started as _started_with_commands
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._common.diagnostic_redaction import REDACTED

_TOKEN = "ghp_" + "Fk3" * 12
_NAMED = "fake-secret-value-0123"
_LEAK = f"remote: Invalid credentials {_TOKEN}\ncurl: password={_NAMED}"


def _clean(text: str) -> None:
    assert _TOKEN not in text
    assert _NAMED not in text
    assert REDACTED in text


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["atk"], returncode, stdout=stdout, stderr=stderr)


def test_child_output_tails_are_redacted() -> None:
    _clean(children.tail(_completed(1, stderr=_LEAK)))
    _clean(children.outcome(_completed(1, stdout="失敗: " + _LEAK.replace("\n", " ")))[1])
    _clean(children.outcome(_completed(1, stderr=_LEAK))[1])


def _no_arguments() -> supervisor_records.LaunchArguments:
    return typing.cast("supervisor_records.LaunchArguments", {})


def test_launch_details_and_query_errors_are_redacted(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parsed = launches._parse("rid", {"request_status": "failed", "diagnostics": [_LEAK]})  # noqa: SLF001
    _clean(parsed.detail)
    with pytest.raises(ValueError, match="起動の記録の状態を読めない") as unreadable:
        launches._parse("rid", {"request_status": "broken", "token": _NAMED, "detail": _LEAK})  # noqa: SLF001
    _clean(str(unreadable.value))

    not_found = _completed(0, stdout=json.dumps({"request_status": "not_found"}))

    def fake_atk(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return not_found if args[1] == "start-status" else _completed(1, stderr=_LEAK)

    monkeypatch.setattr(children, "atk", fake_atk)
    _clean(launches.ensure("sup", "orchestrator:0", _no_arguments, tmp_path).detail)

    monkeypatch.setattr(children, "atk", lambda *_args, **_kwargs: _completed(2, stderr=_LEAK))
    with pytest.raises(ValueError, match="起動の記録を照会できない") as failed:
        launches.ensure("sup", "orchestrator:0", _no_arguments, tmp_path)
    _clean(str(failed.value))


def test_a_launch_refused_while_full_is_not_a_failure(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """満員を失敗に数えると、混雑が続く間に定時公開の再試行が止まり、監査が1時間遅れる。  pyfltr: allow-comment"""

    def fake_atk(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        state = "not_found" if args[1] == "start-status" else "full"
        return _completed(args[1] == "start-submit", stdout=json.dumps({"request_status": state}))

    monkeypatch.setattr(children, "atk", fake_atk)
    assert launches.ensure("sup", "audit:0", _no_arguments, tmp_path).state == "full"


@pytest.mark.parametrize("failing", ["upstream", "fetch", "gh", "update"])
def test_distribution_update_reasons_are_redacted(tmp_path: pathlib.Path, failing: str) -> None:
    head = "a" * 40

    def run(argv: list[str], _cwd: pathlib.Path, _timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(128, stderr=_LEAK) if failing == "upstream" else _completed(0, stdout="origin/develop\n")
        if argv[:2] == ["git", "fetch"]:
            return _completed(128, stderr=_LEAK) if failing == "fetch" else _completed(0)
        if argv[:3] == ["git", "remote", "get-url"]:
            return _completed(0, stdout="https://github.com/example/dotfiles.git\n")
        if argv[:3] == ["gh", "run", "list"]:
            if failing == "gh":
                return _completed(1, stderr=_LEAK)
            return _completed(0, stdout=json.dumps([{"databaseId": 1, "headSha": head}]))
        if argv[:2] == ["gh", "api"]:
            return _completed(0, stdout=json.dumps({"status": "completed", "conclusion": "success"}))
        if argv[0] == "update-dotfiles":
            return _completed(1, stderr="更新を始めた\nfatal: " + _LEAK)
        return _completed(0, stdout=head + "\n")

    def probe(_repo: pathlib.Path, _candidate: str, _branch: str) -> dotfiles_update._VersionResult:  # noqa: SLF001
        return dotfiles_update._VersionResult("mismatch", 0, "不一致")  # noqa: SLF001

    result = dotfiles_update.apply_update(tmp_path, attempted=set(), run=run, command="update-dotfiles", version_probe=probe)
    _clean(result.reason)


def test_periodic_command_result_and_uncaught_errors_are_redacted(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "result.json"
    argv = ["report", "--directory", str(tmp_path), "--supervisor-id", "sup", "--since", "0", "--result", str(out)]
    monkeypatch.setitem(
        periodic_commands.COMMANDS, "report", lambda _context: supervisor_records.CommandResult(True, f"失敗: {_LEAK}")
    )
    monkeypatch.setattr(periodic_commands.private_notes, "default_private_notes", lambda: tmp_path)
    assert periodic_commands.main(argv) == 0
    _clean(json.loads(out.read_text(encoding="utf-8"))["text"])

    def broken() -> pathlib.Path:
        raise ValueError(_LEAK)

    monkeypatch.setattr(periodic_commands.private_notes, "default_private_notes", broken)
    assert periodic_commands.main(argv) != 0
    captured = capsys.readouterr()
    _clean(captured.err)
    assert "ValueError" in captured.err


def test_a_command_start_error_is_redacted(tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, _ = _started_with_commands(tmp_path, ops)

    def refuse(_ident: str, _key: str, _since: float) -> None:
        raise OSError(_LEAK)

    monkeypatch.setattr(ops, "start_command", refuse)
    supervisor.step(_DUE, "gen-1")
    bodies = [pathlib.Path(str(item["body"])).read_text(encoding="utf-8") for item in supervisor.state.pending]
    assert bodies
    for body in bodies:
        _clean(body)


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


def _supervisor(tmp_path: pathlib.Path, ops: FakeOps) -> sv.Supervisor:
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    return supervisor


def test_audit_failure_reason_is_redacted_in_state_and_status(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    from agent_toolkit._atk.loop import cli
    from agent_toolkit._atk.loop_state import state_file

    supervisor = _supervisor(tmp_path, ops)
    supervisor.state.audit_started_at = NOW
    supervisor._record_audit_failure(NOW, f"failed: {_LEAK}")  # noqa: SLF001
    supervisor._save()  # noqa: SLF001
    reason = supervisor.state.audit_last_failure_reason
    assert reason is not None
    _clean(reason)
    raw = state_file.read(tmp_path / "supervisor") or {}
    _clean(json.dumps(raw, ensure_ascii=False))
    _clean(cli.audit_status_line(raw, tmp_path / "supervisor"))


def test_failure_streak_reason_detail_and_journal_are_redacted(
    tmp_path: pathlib.Path, ops: FakeOps, capsys: pytest.CaptureFixture[str]
) -> None:
    supervisor = _supervisor(tmp_path, ops)
    capsys.readouterr()
    for at in (NOW, NOW + supervisor_streaks.FAILURE_NOTICE_SECONDS):
        supervisor._failure_continues(at, "probe", "点検の試験", f"OSError {_LEAK}", f"詳細 {_LEAK}")  # noqa: SLF001
    _clean(json.dumps(supervisor.state.failure_streaks["probe"], ensure_ascii=False))
    _clean(capsys.readouterr().out)


def test_step_and_launch_query_errors_are_redacted_in_the_journal(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    supervisor = _supervisor(tmp_path, ops)
    capsys.readouterr()

    def broken(*_args: object) -> object:
        raise ValueError(_LEAK)

    monkeypatch.setattr(supervisor, "_step", broken)
    supervisor.step(NOW + 30, "gen-1")
    captured = capsys.readouterr()
    _clean(captured.out + captured.err)
    assert "ValueError" in captured.err

    monkeypatch.setattr(ops, "start", broken)
    arguments = typing.cast("supervisor_records.OrchestratorArguments", {})
    assert supervisor._query_launch(NOW + 60, "orchestrator:9", arguments) is None  # noqa: SLF001
    _clean(capsys.readouterr().out)


def test_audit_query_errors_are_redacted_in_the_journal(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    supervisor = _supervisor(tmp_path, ops)
    supervisor.state.periodic_origin = NOW - 24 * 3600
    capsys.readouterr()

    def broken(*_args: object) -> object:
        raise ValueError(_LEAK)

    monkeypatch.setattr(ops, "start", broken)
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    assert supervisor.state.audit_launching
    _clean(capsys.readouterr().out)


def test_inbox_and_budget_errors_are_redacted_in_the_journal(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_args: object, **_kwargs: object) -> object:
        raise ValueError(_LEAK)

    notices = tmp_path / "notices.md"
    notices.write_text("気付いた改善点: 架空の改善点\n", encoding="utf-8")
    monkeypatch.setattr(supervisor_inbox.intake_status, "capture_unsorted", broken)
    monkeypatch.setattr(supervisor_inbox.runtime_inserted, "reported_improvement_lines", lambda text: text.splitlines())
    supervisor_inbox._capture_improvements("session", result=str(notices))  # noqa: SLF001

    supervisor = _supervisor(tmp_path, ops)
    monkeypatch.setattr(supervisor_budget, "proposal", broken)
    supervisor_budget.reconcile(supervisor.state, ops, lambda: None, NOW, waiting=True, interval=60)

    monkeypatch.setattr(supervisor_inbox.message_box, "available", lambda _box: True)
    monkeypatch.setattr(supervisor_inbox.message_box, "claim", broken)
    supervisor.box = tmp_path / "box"
    supervisor._box_polled_at = None  # noqa: SLF001
    supervisor._claim_messages(NOW)  # noqa: SLF001
    out = capsys.readouterr().out
    assert out.count(REDACTED) >= 3
    assert _TOKEN not in out and _NAMED not in out


def test_boot_state_unreadable_parts_are_redacted() -> None:
    def broken() -> list[str]:
        raise ValueError(_LEAK)

    _clean(boot_state._part("題名", "atk agents list", broken))  # noqa: SLF001
