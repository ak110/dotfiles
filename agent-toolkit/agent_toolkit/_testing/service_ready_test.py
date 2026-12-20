import pathlib

import pytest

from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._testing import service_ready


@pytest.mark.windows
def test_denied_read_during_replacement_is_repeated(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windowsで置換の途中に開いた時の`PermissionError`を、失敗にせず読み直す。  pyfltr: allow-comment"""
    assert service_ready.read(tmp_path, "old") is None
    target = {"endpoint": "pipe", "process": "1", "server_instance": "a"}
    answers = [PermissionError(13, "Permission denied"), PermissionError(13, "Permission denied"), target]

    def read_ready(_registry: GenerationRegistry, _generation: str) -> dict[str, str]:
        answer = answers.pop(0)
        if isinstance(answer, PermissionError):
            raise answer
        return answer

    monkeypatch.setattr(GenerationRegistry, "read_ready", read_ready)
    assert service_ready.read(tmp_path, "old") == target
    assert not answers
