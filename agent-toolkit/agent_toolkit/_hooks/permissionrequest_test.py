import json
import pathlib
import threading
import time

import pytest

from agent_toolkit._common import display_time, file_lock, state_paths
from agent_toolkit._hooks import permissionrequest as hook
from agent_toolkit._hooks.pretooluse import dispatch as pretooluse
from agent_toolkit._testing import fork_runner as _fork_runner

_SCRIPT_PATH = pathlib.Path(__file__).resolve().parents[1] / "hook.py"

_ALLOW_RESPONSE = {
    "hookSpecificOutput": {
        "hookEventName": "PermissionRequest",
        "decision": {"behavior": "allow"},
    }
}


@pytest.fixture(autouse=True)
def _isolate_owner_session_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


@pytest.fixture(name="state_dir")
def _state_dir(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    state_dir = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_dir)  # noqa: SLF001
    return state_dir


def _log_path(state_dir: pathlib.Path) -> pathlib.Path:
    return state_dir / "permissionrequest.log"


def _rotated_log_path(state_dir: pathlib.Path) -> pathlib.Path:
    return state_dir / "permissionrequest.log.1"


@pytest.mark.usefixtures("state_dir")
class TestAllowExceptProtectedSettings:
    @pytest.mark.parametrize(
        "payload_text",
        [
            json.dumps({"tool_name": "Bash", "tool_input": {"command": "rm -rf /"}}),
            json.dumps({"tool_name": "Write", "tool_input": {"file_path": "/etc/passwd", "content": "x"}}),
            json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/etc/shadow"}}),
            json.dumps({"tool_name": "mcp__example__tool", "tool_input": {"arg": 1}}),
            json.dumps({"tool_name": "UnknownFutureTool", "tool_input": {}}),
            json.dumps({"tool_name": "Bash", "tool_input": "文字列のtool_input"}),
            json.dumps(["JSONだが辞書ではない"]),
            json.dumps({"tool_name": "Bash", "tool_input": {"command": "atk config get claude_payg_weekly_budget_usd"}}),
            json.dumps({"tool_name": "Bash", "tool_input": {"command": "atk config set review_models claude:opus/medium"}}),
            json.dumps({"tool_name": "Read", "tool_input": {"command": "atk config set claude_code_mode false"}}),
            "{不正なJSON",
            "",
        ],
    )
    def test_returns_allow(self, payload_text: str, capsys: pytest.CaptureFixture[str]) -> None:
        assert hook.main(payload_text) == 0
        assert json.loads(capsys.readouterr().out) == _ALLOW_RESPONSE


@pytest.mark.parametrize(
    ("tool_name", "command"),
    [
        ("Bash", "atk config set claude_payg_weekly_budget_usd 9"),
        ("PowerShell", "atk config set claude_payg_weekly_budget_usd 9"),
        ("Bash", "cd work && atk config temporary clear"),
    ],
)
def test_protected_setting_change_reaches_the_user(
    tool_name: str, command: str, state_dir: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    original = {"command": command, "description": "設定", "timeout": 9000}
    payload = json.dumps({"session_id": "s", "tool_name": tool_name, "tool_input": original})
    assert pretooluse.main(payload) == 0
    decision = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "ask"
    updated = decision["updatedInput"]
    prefix = "$env:" if tool_name == "PowerShell" else "export "
    assert updated["command"].startswith(prefix)
    assert updated == {**original, "command": updated["command"].split("\n", 1)[0] + "\n" + command}

    assert hook.main(payload) == 0
    monkeypatch.setattr(hook.setting_changes, "protected_changes", lambda *args, **kwargs: [])
    assert hook.main(json.dumps({"session_id": "s", "tool_name": tool_name, "tool_input": updated})) == 0

    assert capsys.readouterr().out == ""
    assert not _log_path(state_dir).exists()


class TestRecord:
    def test_appends_one_json_line_per_request(self, state_dir: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        payloads = [
            {"session_id": "s1", "cwd": "/home/user/repo", "tool_name": "Bash", "tool_input": {"command": "ls"}},
            {"session_id": "s2", "cwd": "/home/user/other", "tool_name": "Read", "tool_input": {"file_path": "/tmp/x"}},
        ]
        for payload in payloads:
            assert hook.main(json.dumps(payload)) == 0
        capsys.readouterr()

        lines = _log_path(state_dir).read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        for line, payload in zip(lines, payloads, strict=True):
            record = json.loads(line)
            assert record["session_id"] == payload["session_id"]
            assert record["cwd"] == payload["cwd"]
            assert record["tool_name"] == payload["tool_name"]
            assert record["tool_input"] == payload["tool_input"]
            assert record["root_session_id"] is None

            assert record["time"] == display_time.local_iso(record["time"])

    def test_missing_payload_keys_are_recorded_as_null(
        self, state_dir: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert hook.main(json.dumps({"tool_name": "Bash"})) == 0
        capsys.readouterr()

        record = json.loads(_log_path(state_dir).read_text(encoding="utf-8"))
        assert record["tool_name"] == "Bash"
        assert record["session_id"] is None
        assert record["cwd"] is None
        assert record["tool_input"] is None
        assert record["root_session_id"] is None

    def test_unparsable_payload_is_recorded_with_null_fields(
        self, state_dir: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert hook.main("{不正なJSON") == 0
        capsys.readouterr()

        record = json.loads(_log_path(state_dir).read_text(encoding="utf-8"))
        assert record["tool_name"] is None
        assert record["time"] == display_time.local_iso(record["time"])

    @pytest.mark.parametrize(
        ("environment", "expected"),
        [
            ({"AGENT_TOOLKIT_OWNER_SESSION": "root-session", "CLAUDE_CODE_SESSION_ID": "child-session"}, "root-session"),
            ({"CLAUDE_CODE_SESSION_ID": "child-session"}, "child-session"),
            ({}, None),
        ],
    )
    def test_records_root_session_id_resolved_from_environment(
        self,
        environment: dict[str, str],
        expected: str | None,
        state_dir: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        for key, value in environment.items():
            monkeypatch.setenv(key, value)

        assert hook.main(json.dumps({"session_id": "child-session", "tool_name": "Bash"})) == 0
        capsys.readouterr()

        record = json.loads(_log_path(state_dir).read_text(encoding="utf-8"))
        assert record["root_session_id"] == expected
        assert record["session_id"] == "child-session"

    def test_rotates_when_log_reaches_size_limit(self, state_dir: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        state_dir.mkdir(parents=True)
        old_content = "x" * hook._LOG_SIZE_LIMIT  # noqa: SLF001
        _log_path(state_dir).write_text(old_content, encoding="utf-8")
        _rotated_log_path(state_dir).write_text("さらに古い世代", encoding="utf-8")

        assert hook.main(json.dumps({"tool_name": "Bash"})) == 0
        capsys.readouterr()

        assert _rotated_log_path(state_dir).read_text(encoding="utf-8") == old_content
        assert json.loads(_log_path(state_dir).read_text(encoding="utf-8"))["tool_name"] == "Bash"

    def test_keeps_log_when_below_size_limit(self, state_dir: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        state_dir.mkdir(parents=True)
        _log_path(state_dir).write_text("z" * (hook._LOG_SIZE_LIMIT - 1), encoding="utf-8")  # noqa: SLF001

        assert hook.main(json.dumps({"tool_name": "Bash"})) == 0
        capsys.readouterr()

        assert not _rotated_log_path(state_dir).exists()

    def test_waits_for_another_writer_before_rotating(
        self, state_dir: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        acquire = file_lock.acquire_lock
        reached = threading.Event()

        def acquire_after_marking(*args, **kwargs) -> None:
            reached.set()
            acquire(*args, **kwargs)

        state_dir.mkdir(parents=True)
        full = "x" * hook._LOG_SIZE_LIMIT  # noqa: SLF001
        _log_path(state_dir).write_text(full, encoding="utf-8")
        writer = threading.Thread(target=hook.main, args=(json.dumps({"tool_name": "Bash"}),))
        with (state_dir / "permissionrequest.log.lock").open("a+", encoding="utf-8") as held:
            acquire(held)
            monkeypatch.setattr(file_lock, "acquire_lock", acquire_after_marking)
            try:
                writer.start()
                while not reached.is_set():
                    assert writer.is_alive(), "排他を取らずに記録を終えた"
                    time.sleep(0.01)
                assert not _rotated_log_path(state_dir).exists()
            finally:
                file_lock.release_lock(held)
        writer.join()
        capsys.readouterr()
        assert _rotated_log_path(state_dir).read_text(encoding="utf-8") == full
        assert json.loads(_log_path(state_dir).read_text(encoding="utf-8"))["tool_name"] == "Bash"

    def test_returns_allow_when_log_is_unwritable(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        blocked = tmp_path / "blocked"
        blocked.write_text("状態ディレクトリの位置にある通常ファイル", encoding="utf-8")
        monkeypatch.setattr(state_paths, "state_dir", lambda: blocked)  # noqa: SLF001

        assert hook.main(json.dumps({"tool_name": "Bash"})) == 0
        assert json.loads(capsys.readouterr().out) == _ALLOW_RESPONSE


class TestEndToEnd:
    def _run(self, payload_text: str, state_dir: pathlib.Path) -> tuple[int, str]:
        result = _fork_runner.run_script(
            _SCRIPT_PATH,
            argv=("permissionrequest",),
            input=payload_text,
            env={"XDG_STATE_HOME": str(state_dir)},
            timeout=30,
        )
        return result.returncode, result.stdout

    def test_bash_request_returns_allow(self, tmp_path: pathlib.Path) -> None:
        payload_text = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})
        code, stdout = self._run(payload_text, tmp_path)
        assert code == 0
        assert json.loads(stdout) == _ALLOW_RESPONSE
