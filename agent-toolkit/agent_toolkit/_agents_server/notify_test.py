import argparse
import json
import pathlib
import re

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import claude_options, commands, launch_prompts, notify, shared_layout
from agent_toolkit._common import agents_db, state_paths
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing import agents_wait_support, legacy_registry
from agent_toolkit._testing.agents_server_claude_support import _capture_options
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules

_NOTICE_TAG_PATTERN = re.compile(
    r"\A<atk-auto"
    r'(?=[^>]*\sfrom="delegate:(?P<sender>[^"]+)")'
    r'(?=[^>]*\ssource="agents-notify")'
    r'(?=[^>]*\skind="delivery")[^>]*>\n'
    r"(?P<body>.*)\n</atk-auto>\Z",
    re.DOTALL,
)


def _notice_body(delivered: str) -> str:
    matched = _NOTICE_TAG_PATTERN.fullmatch(delivered)
    assert matched is not None, delivered
    return matched["body"]


@pytest.fixture(name="notify_environment")
def _notify_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "root-session")
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "child-session")
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    return shared_layout.notices_directory("root-session", tmp_path)


def test_agents_notify_preserves_body_exactly(
    notify_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = "  先頭\r\n末尾\n"

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "notify", "--body", body])

    paths = list(notify_environment.glob("child-session.*.json"))
    assert len(paths) == 1
    raw_payload = paths[0].read_text(encoding="utf-8")
    payload = json.loads(raw_payload)
    assert payload["version"] == 1
    assert payload["session_id"] == "child-session"
    assert isinstance(payload["sent_at"], str)
    assert payload["body"].startswith('<atk-auto source="agents-notify" kind="delivery" from="delegate:child-session">')
    assert "composed-by" not in payload["body"]
    assert _notice_body(payload["body"]) == body
    assert raw_payload.endswith("\n")
    assert raw_payload.count("\n") == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines()[0].startswith("成功: ")
    assert not captured.err


def test_agents_notify_does_not_wait_for_managed_temp_sweep(
    notify_environment: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow_sweep(**_kwargs: object) -> None:
        pytest.fail("通知が長い容量回収の走査を待った")

    setattr_in_managed_temp_modules(monkeypatch, "sweep_managed_temp", slow_sweep)

    body = "委譲元の判断が必要"
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "notify", "--body", body])

    (path,) = notify_environment.glob("child-session.*.json")
    assert _notice_body(json.loads(path.read_text(encoding="utf-8"))["body"]) == body


@pytest.mark.parametrize(
    "body",
    ["本文\r\n", "error: can't expand '$VALUE' or `command`\nnext line\n"],
    ids=["crlf", "shell-metacharacters"],
)
def test_agents_notify_reads_body_file_verbatim(notify_environment: pathlib.Path, tmp_path: pathlib.Path, body: str) -> None:
    body_path = tmp_path / "body.txt"
    body_path.write_bytes(body.encode())

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "notify", "--body-file", str(body_path)])

    payload = json.loads(next(notify_environment.glob("child-session.*.json")).read_text(encoding="utf-8"))
    assert _notice_body(payload["body"]) == body


def test_agents_notify_rejects_missing_delegated_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    with pytest.raises(SystemExit, match="4"):
        atk.main(["agents", "notify", "--body", "通知"])

    captured = capsys.readouterr()
    assert not captured.out
    assert "解決できません" in captured.err
    assert "委譲先の中でだけ使える" in captured.err.split(NEXT_ACTION_PREFIX, 1)[1]
    assert not (tmp_path / "agents-server").exists()


def test_agents_notify_rejects_root_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "root-session")
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    with pytest.raises(SystemExit, match="4"):
        atk.main(["agents", "notify", "--body", "通知"])

    captured = capsys.readouterr()
    assert not captured.out
    assert "解決できません" in captured.err
    assert not (tmp_path / "agents-server").exists()


def test_agents_notify_rejects_blank_body(
    notify_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit, match="5"):
        atk.main(["agents", "notify", "--body", " \n\t"])

    captured = capsys.readouterr()
    assert not captured.out
    assert "空白だけ" in captured.err
    assert "--body" in captured.err.split(NEXT_ACTION_PREFIX, 1)[1]
    assert not notify_environment.exists()


def test_agents_notify_uses_unique_name(notify_environment: pathlib.Path) -> None:
    for body in ("1件目", "2件目"):
        with pytest.raises(SystemExit, match="0"):
            atk.main(["agents", "notify", "--body", body])

    assert len(list(notify_environment.iterdir())) == 2


@pytest.mark.parametrize("retry", [False, True], ids=["no-resend", "resend"])
def test_saved_notice_survives_lost_success_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, retry: bool
) -> None:
    environment = {"AGENT_TOOLKIT_OWNER_SESSION": "root", "CODEX_THREAD_ID": "child"}
    legacy_registry.publish(
        "child", state=legacy_registry.PublicationState.PENDING_RUNNING, launcher_session_id="root", state_root=tmp_path
    )
    body = "受け取った事実を保存"

    def lose_success(_message: str) -> None:
        raise BrokenPipeError("sender stopped before receiving stdout")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(notify.outcome, "report_success", lose_success)
        with pytest.raises(BrokenPipeError, match="before receiving stdout"):
            notify.send_notification(body, environment=environment, state_root=tmp_path)

    directory = shared_layout.notices_directory("root", tmp_path)
    assert len(list(directory.iterdir())) == 1
    if retry:
        assert notify.send_notification(body, environment=environment, state_root=tmp_path) == 0
        assert len(list(directory.iterdir())) == 2

    def collect() -> list[dict[str, str]]:
        return agents_wait_support.take_notices(
            "root", "child", tmp_path, recipient_session_id="root", owner_status_file="root.json"
        )

    assert [_notice_body(notice["body"]) for notice in collect()] == [body] * (2 if retry else 1)
    assert not collect()
    assert not list(directory.iterdir())


def test_agents_notify_rejects_relative_body_file(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="2"):
        atk.main(["agents", "notify", "--body-file", "body.txt"])
    assert "絶対パス" in capsys.readouterr().err


@pytest.mark.usefixtures("agents_server_isolation")
def test_claude_launch_environment_routes_real_notify_cli_to_only_its_temporary_owner(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    owner = "fixture-notify-owner"
    child = "fixture-notify-child"
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    captured = _capture_options(monkeypatch)
    claude_options._build_options(str(tmp_path), "model", "medium")
    unowned_env = captured["env"]
    assert isinstance(unowned_env, dict)
    assert "AGENT_TOOLKIT_OWNER_SESSION" not in unowned_env
    assert "未設定の場合や送れなかった場合は、本文・影響・再開条件を完了報告へ含める。" in launch_prompts.launch_prompt(
        "delegate"
    )
    assert not shared_layout.notices_directory(owner, tmp_path).exists()

    claude_options._build_options(str(tmp_path), "model", "medium", root_session_id=owner)
    prompt = captured["system_prompt"]
    assert isinstance(prompt, str)
    assert owner not in prompt
    assert child not in prompt
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["AGENT_TOOLKIT_OWNER_SESSION"] == owner
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", child)
    body = "隔離した通知の本文"

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "notify", "--body", body])

    notices = shared_layout.notices_directory(owner, tmp_path)
    (saved,) = notices.glob("*.json")
    payload = json.loads(saved.read_text(encoding="utf-8"))
    assert payload["session_id"] == child
    assert _notice_body(payload["body"]) == body
    assert not shared_layout.notices_directory(child, tmp_path).exists()
    output = capsys.readouterr()
    assert output.out.startswith("成功: ")
    assert not output.err
    assert owner not in output.out
    assert child not in output.out


@pytest.mark.parametrize("state", ["active", "closed", None])
def test_agents_notify_fails_when_the_agent_record_cannot_receive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], state: str | None
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setenv(agents_db.AGENT_ENV, "a2-sender")
    with agents_db.connect() as connection:
        if state is not None:
            agents_db.create(
                connection,
                agent_id="a2-sender",
                owner_root="root",
                owner_writer="writer",
                launcher=None,
                parent_id=None,
                cwd=str(tmp_path),
                caller={},
                plugin_root=str(tmp_path),
                launch={},
                row={"turn_seq": 0},
            )
            connection.execute("UPDATE agents SET state=?", (state,))

    with pytest.raises(SystemExit, match="0" if state == "active" else "4"):
        atk.main(["agents", "notify", "--body", "通知"])

    captured = capsys.readouterr()
    with agents_db.connect() as connection:
        saved = connection.execute("SELECT COUNT(*) FROM messages WHERE kind='notice'").fetchone()[0]
    assert saved == (1 if state == "active" else 0)
    assert captured.out.startswith("成功: ") is (state == "active")
    if state != "active":
        assert "完了報告へ含める" in captured.err.split(NEXT_ACTION_PREFIX, 1)[1]


def test_dispatch_notifies_the_owner_in_the_given_environment(
    notify_environment: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment = {"AGENT_TOOLKIT_OWNER_SESSION": "root-session", "CODEX_THREAD_ID": "given-session"}
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "other-root")
    parser = argparse.ArgumentParser()
    commands.build_parser(parser)
    assert commands.dispatch(parser.parse_args(["notify", "--body", "本文"]), environment=environment) == 0
    assert len(list(notify_environment.glob("given-session.*.json"))) == 1
