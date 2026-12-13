import io
import json
from typing import Any
from unittest.mock import Mock, call

import pytest

from libexec import install_codex_marketplace as subject


class _RequestBuffer(io.StringIO):
    def close(self) -> None:
        self.requests = self.getvalue()
        super().close()


class _AppServer:
    def __init__(self, settings: dict[str, Any]) -> None:
        version = "sha256:user-layer"
        user = {
            "name": {"type": "user", "profile": None},
            "version": version,
            "config": {"marketplaces": {subject.NAME: settings}},
        }
        messages = (
            {"id": 0, "result": {}},
            {"id": 1, "result": {"layers": [user]}},
            {"id": 2, "result": {"status": "ok"}},
        )
        self.stdout = io.StringIO("".join(json.dumps(message) + "\n" for message in messages))
        self.stdin = _RequestBuffer()

    def wait(self, *, timeout: int) -> int:
        assert timeout == 5
        return 0


@pytest.mark.parametrize(
    ("addition", "writes", "exit_code"),
    [
        (None, True, 0),
        (("sparse_paths", subject.SPARSE_PATHS), False, 0),
        (("source", "https://github.com/example/custom.git"), False, 1),
        (("ref", "custom"), False, 1),
    ],
)
def test_migration_changes_only_the_owned_git_catalog(
    addition: tuple[str, Any] | None, writes: bool, exit_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source: dict[str, Any] = {"source_type": "git", "source": subject.OFFICIAL_URL}
    if addition is not None:
        source[addition[0]] = addition[1]
    app = _AppServer(source)
    spawn = Mock(return_value=app)
    monkeypatch.setattr(subject.subprocess, "Popen", spawn)

    assert subject.main() == exit_code

    assert spawn.call_args.kwargs["start_new_session"] is True
    assert app.stdin.closed and app.stdout.closed
    requests = [json.loads(line) for line in app.stdin.requests.splitlines()]
    names = ["initialize", "initialized", "config/read"]
    assert [request["method"] for request in requests] == names + (["config/value/write"] if writes else [])
    if writes:
        assert requests[-1]["params"] == {
            "keyPath": f"marketplaces.{subject.NAME}.sparse_paths",
            "value": subject.SPARSE_PATHS,
            "mergeStrategy": "upsert",
            "expectedVersion": "sha256:user-layer",
        }


@pytest.mark.parametrize("stdout_open", [True, False])
def test_stalled_server_stops_only_the_owned_process_group(stdout_open: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    process = Mock(pid=42)
    reader = Mock()
    reader.is_alive.return_value = stdout_open
    if not stdout_open:
        process.wait.side_effect = [subject.subprocess.TimeoutExpired("codex", 5), 0]
    stop = Mock()
    monkeypatch.setattr(subject.os, "killpg", stop, raising=False)

    subject._close_app_server(process, reader)

    process.stdin.close.assert_called_once_with()
    stop.assert_called_once_with(42, subject.signal.SIGKILL)
    assert process.wait.call_count == (1 if stdout_open else 2)
    assert reader.join.call_args_list == [call(timeout=5), call(timeout=1)]


def test_popen_is_closed_when_reader_thread_start_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    process = Mock(pid=77)
    process.stdin = Mock()
    process.stdout = Mock()
    monkeypatch.setattr(subject.subprocess, "Popen", Mock(return_value=process))
    stop = Mock()
    monkeypatch.setattr(subject.os, "killpg", stop, raising=False)

    def _fail_start(self: Any) -> None:
        del self
        raise RuntimeError("thread start failed")

    monkeypatch.setattr(subject.threading.Thread, "start", _fail_start)

    assert subject.main() == 1
    process.stdin.close.assert_called_once_with()
    process.stdout.close.assert_called_once_with()
    stop.assert_called_once_with(77, subject.signal.SIGKILL)
    process.wait.assert_called_once_with(timeout=5)
