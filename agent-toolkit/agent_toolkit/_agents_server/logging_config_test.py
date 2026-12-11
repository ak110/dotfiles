import asyncio
import json
import logging
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit._agents_server import logging_config
from agent_toolkit._common import state_paths


def test_configure_logging_reuses_handlers_and_rotation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """設定を繰り返しても同じ保存先へログを一度だけ記録する。

    loggerのhandlerの退避と回収は`pytest_plugin`の自動fixtureが行い、試験は空のhandler一覧から始まる。
    """
    logger = logging.getLogger("agent-toolkit.agents-server")
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    first = logging_config.configure_logging()
    second = logging_config.configure_logging()
    assert first == second == tmp_path / "agents-server.log"
    message = "繰り返し設定後の識別可能な記録"
    logger.warning(message)
    logging_config.flush_logging()
    assert first.read_text(encoding="utf-8").count(message) == 1
    assert capsys.readouterr().err.count(message) == 1


@pytest.mark.windows
def test_writer_uses_current_log_after_another_process_rotates(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(logging_config, "LOG_MAX_BYTES", 1024)
    logger = logging.getLogger("agent-toolkit.agents-server")
    path = logging_config.configure_logging()
    logger.info("parent-before %s", "a" * 400)
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import logging
import pathlib
import sys
from agent_toolkit._agents_server import logging_config
from agent_toolkit._common import state_paths

state_paths.state_dir = lambda: pathlib.Path(sys.argv[1])
logging_config.LOG_MAX_BYTES = 1024
logging_config.configure_logging()
logging.getLogger("agent-toolkit.agents-server").info("child-rotated %s", "b" * 700)
logging_config.close_logging()
""",
            str(tmp_path),
        ],
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert child.returncode == 0, child.stderr
    logger.info("parent-after")
    logging_config.flush_logging()
    previous = (tmp_path / "agents-server.log.1").read_text(encoding="utf-8")
    current = path.read_text(encoding="utf-8")
    assert "parent-before" in previous and "parent-after" not in previous
    assert "child-rotated" in current and "parent-after" in current


def test_instance_diagnostics_independent_of_log_rotation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    logger = logging.getLogger("agent-toolkit.agents-server")
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(logging_config, "_CURRENT_INSTANCE", None)
    monkeypatch.setattr(logging_config, "LOG_MAX_BYTES", 4096)
    try:
        first = logging_config.start_server_instance(environment={}, state_root=tmp_path)
        logging_config.record_instance_event("exited", outcome="normal", exception_type=None, message=None)
        recorded = first.path.read_text(encoding="utf-8")
        logging_config.configure_logging()
        for index in range(200):
            logger.warning("回転させるための記録 %d %s", index, "x" * 100)
        logging_config.flush_logging()
        second = logging_config.start_server_instance(environment={}, state_root=tmp_path)
        logging_config.record_instance_event("exited", outcome="exception", exception_type="RuntimeError", message="x")
    finally:
        logging_config.close_logging()

    assert (tmp_path / "agents-server.log.3").exists()
    assert first.path.read_text(encoding="utf-8") == recorded
    assert second.instance_id != first.instance_id
    assert [json.loads(line)["event"] for line in recorded.splitlines()] == ["started", "exited"]
    reference = logging_config.diagnostics_reference(
        logging_config.InstanceReference(first.instance_id, 1), state_root=tmp_path
    )
    assert reference["status"] == "collected"


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_file_log_redacts_formatted_exceptions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, asynchronous: bool
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    path = logging_config.configure_logging()

    def emit() -> None:
        logging.getLogger("agent-toolkit.agents-server.mcp-tools").warning(
            "-----BEGIN %s-----\nfake-pem-value\n-----END %s-----\nsession-1 %s", "PRIVATE KEY", "PRIVATE KEY", "a" * 40
        )
        logger = logging.getLogger("agent-toolkit.agents-server.new-contract")
        try:
            try:
                raise ValueError("api_key=fake-chain-value")
            except ValueError as error:
                raise RuntimeError("https://fake-user:fake-pass@example.test/path E_TEST") from error
        except RuntimeError:
            logger.exception("Authorization: Bearer %s", "fake-bearer-value")

    if asynchronous:
        emit()
    else:
        await asyncio.to_thread(emit)
    logging_config.flush_logging()
    saved = path.read_text(encoding="utf-8")
    for secret in ("fake-chain-value", "fake-user", "fake-pass", "fake-bearer-value", "fake-pem-value"):
        assert secret not in saved
    assert "session-1" in saved and "a" * 40 in saved
    assert "RuntimeError" in saved and "ValueError" in saved and "example.test/path E_TEST" in saved


def test_instance_redacts_nested_values(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "instance.jsonl"
    assert logging_config.append_instance_event(
        path, writer="server", event="exited", detail={"password": ["password=fake-nested", 7]}
    )
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "fake-nested" not in str(saved)
    assert saved["detail"]["password"][1] == 7


def test_instance_redacts_credential_fields_and_split_text(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "instance.jsonl"
    detail = {
        "api_key": "fake-bare-key",
        "Proxy-Authorization": "fake-proxy-auth",
        "nested": [{"Authorization": "fake-bare-auth", "password": "fake-bare-password"}],
        "max_tokens": 123,
        "escaped": json.dumps(json.dumps({"token": "fake-escaped-token"})),
        "cut": "-----BEGIN " + "PRIVATE KEY-----\nfake-cut-key",
        "message": "Authorization: Bearer fake-header code=E401 host=example.test stage=start",
    }
    assert logging_config.append_instance_event(path, writer="server", event="exited", detail=detail)
    text = path.read_text(encoding="utf-8")
    for secret in (
        "fake-bare-key",
        "fake-proxy-auth",
        "fake-bare-auth",
        "fake-bare-password",
        "fake-escaped-token",
        "fake-cut-key",
        "fake-header",
    ):
        assert secret not in text
    saved = json.loads(text)["detail"]
    assert saved["max_tokens"] == 123
    assert "code=E401 host=example.test stage=start" in saved["message"]
