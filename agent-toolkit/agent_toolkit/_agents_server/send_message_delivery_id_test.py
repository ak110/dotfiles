"""send_messageの配送IDが、受理の前に予約され、同じIDを二度配送しないことを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import typing

import pytest

from agent_toolkit._agents_server import delivery_records, mcp_tools
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.agents_server_support import (
    _complete,
    _manager_with_fake,
    _observed_input_params,
    _recording_candidates,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

PERMIT = {"instruction": "統合許可", "supplement": "承認HEAD: " + "a" * 40, "delivery_id": "lane-01-u-g3-order"}


class ServerDied(Exception):
    """バックエンドが受理した後、配送IDを確定する前にサーバーが落ちたことを表す。  pyfltr: allow-comment"""


async def _started(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, manager: typing.Any) -> str:
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
    started = await mcp_tools.start(
        str(tmp_path), subagent_md_path="exec", extra_params=_observed_input_params("exec.subagent.md", tmp_path)
    )
    return str(started["session_id"])


@pytest.mark.asyncio
async def test_same_delivery_id_is_delivered_once(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        session_id = await _started(monkeypatch, tmp_path, manager)
        first = await mcp_tools.send_message(session_id, **PERMIT)
        sent = backend.send_calls
        again = await mcp_tools.send_message(session_id, **PERMIT)
        assert first["delivery"] in ("reply_started", "steered")
        assert again["delivery"] == "reply_duplicate" and "next_action" in again
        assert backend.send_calls == sent
        other = await mcp_tools.send_message(session_id, **{**PERMIT, "delivery_id": "lane-01-u-g4-order"})
        assert other["delivery"] in ("reply_started", "steered") and backend.send_calls == sent + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["reply_ambiguous", "server_died"])
async def test_unconfirmed_delivery_is_never_resent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, failure: str
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        session_id = await _started(monkeypatch, tmp_path, manager)
        calls: list[str] = []

        async def unconfirmed(_session: typing.Any, prompt: str) -> dict[str, typing.Any]:
            calls.append(prompt)
            if failure == "server_died":
                raise ServerDied
            return {"delivery": "reply_ambiguous", "previous_result": None}

        monkeypatch.setattr(backend, "send_message", unconfirmed)
        if failure == "server_died":
            with pytest.raises(ActionableError, match="配送区分: undetermined") as raised:
                await mcp_tools.send_message(session_id, **PERMIT)
            assert isinstance(raised.value.__cause__, ServerDied)
        else:
            assert (await mcp_tools.send_message(session_id, **PERMIT))["delivery"] == "reply_ambiguous"
        again = await mcp_tools.send_message(session_id, **PERMIT)
        assert again["delivery"] == "reply_ambiguous"
        assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "expected"), [("reply_started", "reply_duplicate"), ("reply_ambiguous", "reply_ambiguous")])
async def test_known_delivery_id_is_answered_before_a_successor_is_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, first: str, expected: str
) -> None:
    """受理済み・未確定のIDは、担当が完了して後任が要る状態でも後任の起動を求めない。  pyfltr: allow-comment"""
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        session_id = await _started(monkeypatch, tmp_path, manager)
        original = backend.send_message

        async def answered(session: typing.Any, prompt: str) -> dict[str, typing.Any]:
            if first == "reply_ambiguous":
                return {"delivery": "reply_ambiguous", "previous_result": None}
            return await original(session, prompt)

        monkeypatch.setattr(backend, "send_message", answered)
        assert (await mcp_tools.send_message(session_id, **PERMIT))["delivery"] in (first, "steered")
        _complete(manager.sessions[session_id], message="統合を終えた")
        again = await mcp_tools.send_message(session_id, **PERMIT, new_assignment=True)
        assert again["delivery"] == expected
        fresh = await mcp_tools.send_message(session_id, **{**PERMIT, "delivery_id": "lane-01-u-g4-order"}, new_assignment=True)
        assert fresh["delivery"] == "reply_handoff_required"


@pytest.mark.asyncio
async def test_undelivered_reply_releases_the_id(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        session_id = await _started(monkeypatch, tmp_path, manager)
        original = backend.send_message

        async def failed_once(session: typing.Any, prompt: str) -> dict[str, typing.Any]:
            monkeypatch.setattr(backend, "send_message", original)
            del session, prompt
            return {"delivery": "reply_failed", "previous_result": None}

        monkeypatch.setattr(backend, "send_message", failed_once)
        assert (await mcp_tools.send_message(session_id, **PERMIT))["delivery"] == "reply_failed"
        assert (await mcp_tools.send_message(session_id, **PERMIT))["delivery"] in ("reply_started", "steered")


def test_reservation_survives_a_restart(tmp_path: pathlib.Path) -> None:
    before = delivery_records.DeliveryRecords.under("root", tmp_path)
    assert before.reserve("s-1", "d-1") is None
    after = delivery_records.DeliveryRecords.under("root", tmp_path)
    assert after.reserve("s-1", "d-1") == "reserved"
    after.settle("s-1", "d-1", "reply_started")
    assert delivery_records.DeliveryRecords.under("root", tmp_path).reserve("s-1", "d-1") == "accepted"
    assert delivery_records.DeliveryRecords.under("root", tmp_path).reserve("s-2", "d-1") is None


@pytest.mark.parametrize("settled", ["reply_started", "reply_ambiguous", None])
def test_late_not_delivered_result_preserves_existing_or_replaced_reservation(
    tmp_path: pathlib.Path, settled: str | None
) -> None:
    ledger = delivery_records.DeliveryRecords.under("root", tmp_path)
    other = delivery_records.DeliveryRecords.under("root", tmp_path)
    assert ledger.reserve("s", "d", attempt="first") is None
    ledger.settle("s", "d", settled, attempt="first")
    if settled is None:
        assert other.reserve("s", "d", attempt="second") is None
    ledger.not_delivered("s", "d", "first")
    expected = {"reply_started": "accepted", "reply_ambiguous": "unconfirmed", None: "reserved"}[settled]
    assert other.known("s", "d") == expected
    if settled is None:
        other.not_delivered("s", "d", "second")
        assert ledger.known("s", "d") == "not_delivered"


def test_old_reservation_without_the_attempt_is_not_proof_of_non_delivery(tmp_path: pathlib.Path) -> None:
    ledger = delivery_records.DeliveryRecords.under("root", tmp_path)
    assert ledger.reserve("s", "d") is None
    ledger.not_delivered("s", "d", "fresh")
    assert ledger.known("s", "d") == "reserved"
