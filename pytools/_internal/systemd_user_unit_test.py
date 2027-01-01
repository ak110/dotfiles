import pathlib
import subprocess
import typing

import pytest

from pytools._internal import common, systemd_user_unit


def _show_aware(stdout: str = "Linger=yes", returncode: int = 0, *, stable: bool = False):

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        if command[2] in {"is-enabled", "is-active"}:
            return subprocess.CompletedProcess(command, 0 if stable else 1, "", "")
        return subprocess.CompletedProcess(command, returncode, stdout, "")

    return run


def _recording(commands: list[list[str]], *, stable: bool = False):
    inner = _show_aware(stable=stable)

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return inner(command, **kwargs)

    return run


def test_setup_writes_and_applies_unit(tmp_path: pathlib.Path, monkeypatch: typing.Any) -> None:
    executable = tmp_path / "bin/tool"
    executable.parent.mkdir()
    executable.write_text("", encoding="utf-8")
    unit = tmp_path / "tool.service"
    commands: list[list[str]] = []

    monkeypatch.setattr(common, "run_subprocess", _recording(commands))
    assert systemd_user_unit.setup(
        unit_path=unit,
        executable_path=executable,
        unit_content="unit\n",
        log_tag="test",
        service_name="tool.service",
    )
    assert unit.read_text(encoding="utf-8") == "unit\n"
    assert [command for command in commands if command[2] != "show"][:5] == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "is-enabled", "tool.service"],
        ["systemctl", "--user", "is-active", "tool.service"],
        ["systemctl", "--user", "enable", "tool.service"],
        ["systemctl", "--user", "restart", "--no-block", "tool.service"],
    ]


def test_setup_records_known_restart_reasons_before_restart(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")
    events: list[tuple[str, str]] = []
    systemctl_run = _show_aware()

    def run_command(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        events.append(("command", " ".join(command)))
        return systemctl_run(command, **kwargs)

    def run_journal(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == ["systemd-cat", "--identifier=tool-setup", "--priority=info"]
        events.append(("journal", str(kwargs["input"])))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(common, "run_subprocess", run_command)
    monkeypatch.setattr(systemd_user_unit.subprocess, "run", run_journal)
    assert systemd_user_unit.setup(
        unit_path=tmp_path / "tool.service",
        executable_path=executable,
        unit_content="unit\n",
        log_tag="test",
        service_name="tool.service",
        restart_needed=True,
        journal_identifier="tool-setup",
    )
    journal_index = next(index for index, event in enumerate(events) if event[0] == "journal")
    restart_index = next(
        index for index, event in enumerate(events) if event == ("command", "systemctl --user restart --no-block tool.service")
    )
    assert journal_index < restart_index
    assert events[journal_index][1] == ("tool.serviceを再起動します: ユニット更新, ランチャー更新, 初回有効化, 非稼働\n")


def test_setup_skips_missing_executable(tmp_path: pathlib.Path) -> None:
    assert not systemd_user_unit.setup(
        unit_path=tmp_path / "tool.service",
        executable_path=tmp_path / "missing",
        unit_content="unit\n",
        log_tag="test",
        service_name="tool.service",
    )


def test_setup_does_not_rewrite_matching_unit(tmp_path: pathlib.Path, monkeypatch: typing.Any) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")
    unit = tmp_path / "tool.service"
    unit.write_text("unit\n", encoding="utf-8")
    commands: list[list[str]] = []

    def unexpected_write(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("一致するユニットを書き直した")

    monkeypatch.setattr(common, "run_subprocess", _recording(commands, stable=True))
    monkeypatch.setattr(common, "atomic_write_text", unexpected_write)
    assert not systemd_user_unit.setup(
        unit_path=unit,
        executable_path=executable,
        unit_content="unit\n",
        log_tag="test",
        service_name="tool.service",
    )
    assert commands == [
        ["systemctl", "--user", "is-enabled", "tool.service"],
        ["systemctl", "--user", "is-active", "tool.service"],
        ["loginctl", "show-user", systemd_user_unit.getpass.getuser(), "--property=Linger"],
    ]


@pytest.mark.parametrize(
    ("enabled", "active", "restart_needed", "expected_actions"),
    [
        (False, True, False, ["enable", "restart"]),
        (True, False, False, ["restart"]),
        (True, True, True, ["restart"]),
    ],
)
def test_setup_repairs_service_state_or_launcher_change(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    active: bool,
    restart_needed: bool,
    expected_actions: list[str],
) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")
    unit = tmp_path / "tool.service"
    unit.write_text("unit\n", encoding="utf-8")
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        commands.append(command)
        if command[2] == "is-enabled":
            return subprocess.CompletedProcess(command, 0 if enabled else 1, "", "")
        if command[2] == "is-active":
            return subprocess.CompletedProcess(command, 0 if active else 3, "", "")
        return subprocess.CompletedProcess(command, 0, "Linger=yes", "")

    monkeypatch.setattr(common, "run_subprocess", run)
    assert systemd_user_unit.setup(
        unit_path=unit,
        executable_path=executable,
        unit_content="unit\n",
        log_tag="test",
        service_name="tool.service",
        restart_needed=restart_needed,
    )
    actions = [command[2] for command in commands if command[2] in {"enable", "restart"}]
    assert actions == expected_actions


def test_setup_uses_atomic_write(tmp_path: pathlib.Path, monkeypatch: typing.Any) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")
    writes: list[tuple[pathlib.Path, str, int, str]] = []

    def write(path: pathlib.Path, content: str, *, mode: int, tag: str) -> bool:
        writes.append((path, content, mode, tag))
        return True

    monkeypatch.setattr(common, "atomic_write_text", write)
    monkeypatch.setattr(common, "run_subprocess", _show_aware())
    unit = tmp_path / "tool.service"
    assert systemd_user_unit.setup(
        unit_path=unit,
        executable_path=executable,
        unit_content="unit\n",
        log_tag="test",
        service_name="tool.service",
    )
    assert writes == [(unit, "unit\n", 0o644, "test")]


@pytest.mark.parametrize(
    ("failed_label", "return_value"),
    [
        ("daemon-reload", 1),
        ("enable", 2),
        ("restart", 3),
    ],
)
def test_setup_raises_for_systemctl_failures(
    tmp_path: pathlib.Path,
    monkeypatch: typing.Any,
    failed_label: str,
    return_value: int,
) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        if command[2] in {"is-enabled", "is-active"}:
            return subprocess.CompletedProcess(command, 1, "", "")
        label = command[2] if command[:2] == ["systemctl", "--user"] else "loginctl"
        code = return_value if label == failed_label else 0
        return subprocess.CompletedProcess(command, code, "Linger=yes", "Unit tool.service not found" if code else "")

    monkeypatch.setattr(common, "run_subprocess", run)
    with pytest.raises(systemd_user_unit.SetupError, match=f"{failed_label}に失敗") as excinfo:
        systemd_user_unit.setup(
            unit_path=tmp_path / "tool.service",
            executable_path=executable,
            unit_content="unit\n",
            log_tag="test",
            service_name="tool.service",
        )
    assert "Unit tool.service not found" in str(excinfo.value)
    assert not isinstance(excinfo.value, systemd_user_unit.UserManagerUnavailableError)


@pytest.mark.parametrize(
    ("states", "stalled", "failure"),
    [
        (["deactivating/12"], True, None),
        (["deactivating/12", "failed/12", "active/"], False, None),
        (["deactivating/12", "failed/"], False, "起動しません"),
        (["timeout", "deactivating/12", "timeout", "active/"], False, None),
    ],
    ids=["slow-stop", "started", "start-failed", "query-timed-out"],
)
def test_setup_follows_the_restart_it_requested(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    states: list[str],
    stalled: bool,
    failure: str | None,
) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")
    group = tmp_path / "cgroup/app.slice/tool.service"
    group.mkdir(parents=True)
    (group / "cgroup.procs").write_text("101\n102\n", encoding="utf-8")
    monkeypatch.setattr(systemd_user_unit, "_CGROUP_ROOT", tmp_path / "cgroup")
    monkeypatch.setattr(systemd_user_unit, "_RESTART_POLL_SECONDS", 0.0)
    if stalled:
        monkeypatch.setattr(systemd_user_unit, "_RESTART_WAIT_SECONDS", 0.0)

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str] | None:
        if command[0] == "ps":
            return subprocess.CompletedProcess(command, 0, f"{command[-1]} D jbd2_log_wait_commit\n", "")
        if command[2] != "show":
            return subprocess.CompletedProcess(command, 0, "", "")
        state = states.pop(0) if len(states) > 1 else states[0]
        if state == "timeout":
            return None
        active, job = state.split("/")
        return subprocess.CompletedProcess(
            command, 0, f"ActiveState={active}\nJob={job}\nControlGroup=/app.slice/tool.service\n", ""
        )

    def setup() -> bool:
        return systemd_user_unit.setup(
            unit_path=tmp_path / "tool.service",
            executable_path=executable,
            unit_content="unit\n",
            log_tag="test",
            service_name="tool.service",
        )

    monkeypatch.setattr(common, "run_subprocess", run)
    with caplog.at_level("INFO"):
        if failure is None:
            assert setup()
            assert not setup()
        else:
            with pytest.raises(systemd_user_unit.SetupError, match=failure):
                setup()
    assert ("101,102 D jbd2_log_wait_commit" in caplog.text) is stalled


@pytest.mark.parametrize(
    ("states", "failures"),
    [
        (["active/5/", "failed/5/12", "active/0/"], [False, False]),
        (["active/5/", "activating/0/", "activating/2/"], [False, True]),
        ([None, "activating/3/", None, "activating/5/"], [False, False, True]),
    ],
    ids=["between-stop-and-start", "crash-loop-after-the-count-was-reset", "query-timed-out"],
)
def test_watch_judges_the_start_requested_by_the_restart(
    monkeypatch: pytest.MonkeyPatch, states: list[str | None], failures: list[bool]
) -> None:
    def show(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str] | None:
        if (state := states.pop(0)) is None:
            return None
        active, restarts, job = state.split("/")
        return subprocess.CompletedProcess(command, 0, f"ActiveState={active}\nNRestarts={restarts}\nJob={job}\n", "")

    monkeypatch.setattr(common, "run_subprocess", show)
    failure = systemd_user_unit.watch_start("tool.service", "test")
    assert [failure() is not None for _ in failures] == failures


@pytest.mark.parametrize(
    ("loginctl_result", "expected", "next_command"),
    [
        (None, "linger状態を確認できません", "loginctl show-user test-user --property=Linger"),
        (
            subprocess.CompletedProcess(["loginctl"], 1, "", ""),
            "linger確認: 失敗",
            "loginctl show-user test-user --property=Linger",
        ),
        (subprocess.CompletedProcess(["loginctl"], 0, "Linger=no", ""), "linger 無効", "sudo loginctl enable-linger test-user"),
        (subprocess.CompletedProcess(["loginctl"], 0, "Linger=yes", ""), None, None),
    ],
    ids=["unavailable", "failed", "disabled", "enabled"],
)
def test_setup_reports_user_session_persistence(
    tmp_path: pathlib.Path,
    monkeypatch: typing.Any,
    caplog: pytest.LogCaptureFixture,
    loginctl_result: subprocess.CompletedProcess[str] | None,
    expected: str | None,
    next_command: str | None,
) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")
    loginctl_commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str] | None:
        del kwargs
        if command[0] == "loginctl":
            loginctl_commands.append(command)
            return loginctl_result
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(common, "run_subprocess", run)
    monkeypatch.setattr(systemd_user_unit.getpass, "getuser", lambda: "test-user")
    with caplog.at_level("INFO"):
        result = systemd_user_unit.setup(
            unit_path=tmp_path / "tool.service",
            executable_path=executable,
            unit_content="unit\n",
            log_tag="test",
            service_name="tool.service",
        )
    assert result is True
    assert loginctl_commands == [["loginctl", "show-user", "test-user", "--property=Linger"]]
    if expected is None:
        assert "linger" not in caplog.text.lower()
    else:
        assert expected in caplog.text
        assert next_command is not None and next_command in caplog.text


@pytest.mark.parametrize(("stderr", "message"), [("", "状態を取得できません"), ("show failed detail", "show failed detail")])
def test_watch_raises_when_state_query_fails(monkeypatch: pytest.MonkeyPatch, stderr: str, message: str) -> None:
    monkeypatch.setattr(common, "run_subprocess", lambda command, **_: subprocess.CompletedProcess(command, 1, "", stderr))
    with pytest.raises(systemd_user_unit.SetupError, match=message):
        systemd_user_unit.watch_start("tool.service", "test")


def test_setup_raises_when_unit_write_fails(tmp_path: pathlib.Path, monkeypatch: typing.Any) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")
    monkeypatch.setattr(common, "atomic_write_text", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: pytest.fail("systemctlを呼ばない"))
    with pytest.raises(OSError, match="書き込みに失敗"):
        systemd_user_unit.setup(
            unit_path=tmp_path / "tool.service",
            executable_path=executable,
            unit_content="unit\n",
            log_tag="test",
            service_name="tool.service",
        )


_BUS_ERROR = "Failed to connect to user scope bus via local transport: 接続を拒否されました"


def _unreachable_run(commands: list[list[str]]):

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        commands.append(command)
        return subprocess.CompletedProcess(command, 1, "", _BUS_ERROR)

    return run


def test_setup_reports_user_manager_unavailable_without_enable(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")
    unit = tmp_path / "tool.service"
    unit.write_text("unit\n", encoding="utf-8")
    commands: list[list[str]] = []
    monkeypatch.setattr(common, "run_subprocess", _unreachable_run(commands))
    monkeypatch.setattr(systemd_user_unit.os, "getuid", lambda: 4321)
    with pytest.raises(systemd_user_unit.UserManagerUnavailableError) as excinfo:
        systemd_user_unit.setup(
            unit_path=unit,
            executable_path=executable,
            unit_content="unit\n",
            log_tag="test",
            service_name="tool.service",
        )
    assert "ユーザーマネージャー" in str(excinfo.value)
    assert _BUS_ERROR in str(excinfo.value)
    assert "sudo systemctl start user@4321.service" in excinfo.value.next_action
    assert not [command for command in commands if command[2] in {"enable", "restart"}]


def test_linger_failure_warning_includes_stderr(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        if command[0] == "loginctl":
            return subprocess.CompletedProcess(command, 1, "", "loginctl detail")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(common, "run_subprocess", run)
    with caplog.at_level("INFO"):
        assert systemd_user_unit.setup(
            unit_path=tmp_path / "tool.service",
            executable_path=executable,
            unit_content="unit\n",
            log_tag="test",
            service_name="tool.service",
        )
    assert "loginctl detail" in caplog.text


@pytest.mark.parametrize(("failing", "restart_needed"), [("daemon-reload", False), ("restart", False), ("restart", True)])
def test_setup_resumes_application_that_failed_halfway(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failing: str, restart_needed: bool
) -> None:
    executable = tmp_path / "tool"
    executable.write_text("", encoding="utf-8")
    unit = tmp_path / "tool.service"
    unit.write_text("unit\n" if restart_needed else "old\n", encoding="utf-8")
    commands: list[list[str]] = []
    succeed = _recording(commands, stable=True)

    def fail(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        result = succeed(command, **kwargs)
        return subprocess.CompletedProcess(command, 1, "", "timed out") if failing in command else result

    def setup(*, restart_needed: bool = False) -> None:
        commands.clear()
        systemd_user_unit.setup(
            unit_path=unit,
            executable_path=executable,
            unit_content="unit\n",
            log_tag="test",
            service_name="tool.service",
            restart_needed=restart_needed,
        )

    restart = ["systemctl", "--user", "restart", "--no-block", "tool.service"]
    monkeypatch.setattr(common, "run_subprocess", fail)
    with pytest.raises(systemd_user_unit.SetupError):
        setup(restart_needed=restart_needed)
    monkeypatch.setattr(common, "run_subprocess", succeed)
    setup()
    assert ["systemctl", "--user", "daemon-reload"] in commands
    assert restart in commands
    setup()
    assert restart not in commands
