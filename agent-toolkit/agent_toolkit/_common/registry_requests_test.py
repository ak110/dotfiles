from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._common import registry_requests
from agent_toolkit._testing import legacy_service_requests


def test_result_is_read_from_the_request_or_from_the_older_response_file(tmp_path: pathlib.Path) -> None:
    request = tmp_path / "token.effort-request"
    response = request.with_suffix(".effort-response")
    registry_requests.write_request(request, {"version": 1})
    assert registry_requests.read_result(request, response) == (None, None)
    response.write_text('{"observed": "古いバージョン"}', encoding="utf-8")
    assert registry_requests.read_result(request, response) == ('{"observed": "古いバージョン"}', None)
    legacy_service_requests.answer(request, {"observed": "完了"})
    text, denial = registry_requests.read_result(request, response)
    assert text is not None and json.loads(text) == {"observed": "完了"} and denial is None


def test_inaccessible_result_can_be_read_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = tmp_path / "busy.effort-request"
    response = request.with_suffix(".effort-response")
    registry_requests.write_request(request, {"version": 1})
    legacy_service_requests.answer(request, {"observed": "完了"})
    original = pathlib.Path.read_text

    def denied(path, **kwargs):
        if path.name.endswith("-result"):
            raise PermissionError("一時的な共有拒否")
        return original(path, **kwargs)

    with monkeypatch.context() as attempt:
        attempt.setattr(pathlib.Path, "read_text", denied)
        text, denial = registry_requests.read_result(request, response)
    assert text is None and isinstance(denial, PermissionError)
    text, denial = registry_requests.read_result(request, response)
    assert text is not None and json.loads(text) == {"observed": "完了"} and denial is None
