"""更新の前から動く管理サービスへ頼む、担当の解放の要求。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import threading
import time
import types
from typing import Any

import pytest

from agent_toolkit._common import registry_requests, session_registry, session_release
from agent_toolkit._testing import legacy_registry, legacy_service_requests


def _publish(tmp_path: pathlib.Path, *, turn_seq: int = 0, resuming: bool = False) -> None:
    owner = session_registry.owner_process()
    assert owner is not None
    states = legacy_registry.PublicationState
    legacy_registry.publish(
        "child",
        state=states.PENDING_RUNNING if resuming else states.RESULT_COMPLETED,
        cwd=str(tmp_path),
        turn_seq=turn_seq,
        processes=(owner,),
        state_root=tmp_path,
    )


def _respond(tmp_path: pathlib.Path, condition: str) -> None:
    while not (requests := legacy_service_requests.pending("release", tmp_path)):
        time.sleep(0.001)
    packet = json.loads(requests[0].read_text(encoding="utf-8"))
    result = {"session_id": "child", "record_digest": packet["record_digest"]}
    if condition == "resumed":
        _publish(tmp_path, turn_seq=2, resuming=True)
        return
    if condition == "released":
        legacy_registry.release("child", reason="stopped", state_root=tmp_path)
    elif condition == "failed":
        result["error"] = "解放に失敗"
    elif condition == "other-record":
        result["record_digest"] = "other"
    legacy_service_requests.answer(requests[0], result)


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("released", None),
        ("failed", "解放に失敗"),
        ("residual", "解放済みを示さない"),
        ("other-record", "対象を検収できない"),
        ("resumed", "再開した"),
    ],
)
def test_release_is_accepted_only_after_the_owner_released_the_same_record(
    tmp_path: pathlib.Path, condition: str, expected: str | None
) -> None:
    _publish(tmp_path)
    responder = threading.Thread(target=_respond, args=(tmp_path, condition))
    responder.start()
    try:
        reason = session_release.request_release("child", tmp_path, deadline=time.monotonic() + 10, state_root=tmp_path)
    finally:
        responder.join()
    assert reason is None if expected is None else reason is not None and expected in reason


@pytest.mark.parametrize("persistent", [False, True])
def test_read_denial_is_retried_and_reported_when_it_lasts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, persistent: bool
) -> None:
    _publish(tmp_path)
    original_read, original_write = pathlib.Path.read_text, registry_requests.write_request
    denied: list[pathlib.Path] = []

    def read_text(self: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        if self.name.endswith(".release-request-result") and (persistent or not denied):
            denied.append(self)
            raise PermissionError(13, "modeled sharing violation", str(self))
        return original_read(self, *args, **kwargs)

    def write(path: pathlib.Path, packet: dict[str, Any]) -> None:
        original_write(path, packet)
        legacy_service_requests.answer(
            path, {"session_id": "child", "record_digest": packet["record_digest"], "error": "解放に失敗"}
        )

    started = time.monotonic()
    ticks = iter(range(10_000))
    clock = types.SimpleNamespace(monotonic=lambda: started + next(ticks), sleep=lambda _seconds: None)
    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    monkeypatch.setattr(registry_requests, "write_request", write)
    monkeypatch.setattr(session_release, "time", clock)
    reason = session_release.request_release("child", tmp_path, deadline=started + 30, state_root=tmp_path)
    assert denied and reason is not None
    if persistent:
        assert "期限までに" in reason and str(denied[0]) in reason and "modeled sharing violation" in reason
    else:
        assert "解放に失敗" in reason
