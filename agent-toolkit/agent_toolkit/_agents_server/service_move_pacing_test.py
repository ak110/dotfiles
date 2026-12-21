import enum
import pathlib
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import service_coordinator, service_move_pacing, service_state
from agent_toolkit._agents_server.service_coordinator_test import _coordinator
from agent_toolkit._common.next_action import ActionableError


class _Unsupported(enum.Enum):
    CASE = 1


def _unsupported_error() -> service_state.UnsupportedStateEnum:
    with pytest.raises(service_state.UnsupportedStateEnum) as error:
        service_state._StateCodec().encode(_Unsupported.CASE)
    return error.value


@pytest.mark.parametrize("entry", ["explicit", "ended", "restore-without-reservation", "restore-with-reservation"])
@pytest.mark.asyncio
async def test_move_admission_observes_finished_failure_before_the_next_tick(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch, current=False)
    identifier = session.session_id
    now = 0.0
    monkeypatch.setattr(service_move_pacing, "now", lambda: now)
    monkeypatch.setattr(coordinator, "_runtime", None)
    monkeypatch.setattr(coordinator, "_reclaim_from_older", AsyncMock(return_value=False))
    monkeypatch.setattr(service_coordinator, "restore_generation", AsyncMock())
    attempt = AsyncMock(side_effect=OSError("synthetic unavailable"))
    monkeypatch.setattr(coordinator, "_move", attempt)
    pending = None
    if entry.startswith("restore"):
        pending = Mock(reservation=None if entry == "restore-without-reservation" else ({"generation": "G3"}, "transfer"))
        coordinator._pending_restores[identifier] = pending
        coordinator._uncertain[identifier] = "synthetic uncertainty"
    coordinator._schedule_move(identifier, retry=True)
    with pytest.raises(OSError):
        await coordinator._moving[identifier]
    if entry == "explicit":
        assert await coordinator.move(identifier) == {"moved": False}
    elif entry == "ended":
        coordinator.boundary(session, None)
    else:
        await coordinator.tick()
        with pytest.raises(ActionableError, match="所有を確定できない"):
            await coordinator.move(identifier)
        assert coordinator._pending_restores[identifier] is pending
    assert identifier not in coordinator._moving
    attempt.assert_awaited_once()
    now = 4.999
    await coordinator.tick()
    assert identifier not in coordinator._moving
    now = 5.0
    await coordinator.tick()
    with pytest.raises(OSError):
        await coordinator._moving[identifier]
    assert attempt.await_count == 2


@pytest.mark.parametrize(
    "mode",
    ["uncertain", "mixed-unidentified-target", "typed-target-change", "typed-same-target", "generic-recovers"],
)
@pytest.mark.asyncio
async def test_failed_moves_respect_delays_and_stop_until_the_condition_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch, current=False)
    identifier = session.session_id
    current: dict[str, object] = (
        {"generation": "", "epoch": 3, "process": ""}
        if mode == "mixed-unidentified-target"
        else {"generation": "G3", "epoch": 3, "process": "3:new"}
    )
    monkeypatch.setattr(coordinator.registry, "current", lambda: current)
    monkeypatch.setattr(coordinator, "_runtime", None)
    monkeypatch.setattr(coordinator, "_reclaim_from_older", AsyncMock(return_value=False))
    monkeypatch.setattr(service_coordinator, "restore_generation", AsyncMock())
    _time = 0
    monkeypatch.setattr(service_move_pacing, "now", lambda: float(_time))
    attempts: list[int] = []
    recovered = False

    async def fail(_identifier: str, *, retry: bool) -> dict:
        attempts.append(_time)
        if mode.startswith("typed"):
            if recovered:
                return {"moved": True}
            identity = service_move_pacing.move_identity(session, current)
            raise service_move_pacing.UnsentMoveFailure(_unsupported_error(), identity)
        if mode == "generic-recovers":
            if len(attempts) >= 7:
                return {"moved": True}
            raise TypeError(str(_unsupported_error()))
        if mode == "mixed-unidentified-target":
            errors: tuple[Exception, ...] = (
                KeyError("missing broker resource"),
                ConnectionRefusedError("destination vanished"),
                RuntimeError("transient failure"),
            )
            raise errors[(len(attempts) - 1) % len(errors)]
        assert retry
        raise EOFError("synthetic lost response")

    monkeypatch.setattr(coordinator, "_move", fail)
    pending = None
    if mode == "uncertain":
        pending = Mock(reservation=(current, "transfer"))
        coordinator._pending_restores[identifier] = pending
        coordinator._uncertain[identifier] = "synthetic lost response"
    for _time in range(601):
        await coordinator.tick()
        if (task := coordinator._moving.get(identifier)) is not None:
            if mode == "generic-recovers" and len(attempts) == 6 and _time == 201:
                assert await task == {"moved": True}
                await coordinator.tick()
                break
            with pytest.raises((service_move_pacing.UnsentMoveFailure, EOFError, TypeError, KeyError, OSError, RuntimeError)):
                await task
    expected = [0, 6, 17, 38, 79, 140]
    terminal = [record for record in caplog.records if "未対応の会話状態の移譲の自動再試行を停止します" in record.message]
    if mode == "generic-recovers":
        assert attempts == [*expected, 201]
        assert not terminal
        assert identifier not in coordinator._move_backoff
        return
    if mode in {"uncertain", "mixed-unidentified-target"}:
        assert attempts == [*expected, *range(201, 507, 61)]
        stopped = [record for record in caplog.records if "失敗が続く会話の移譲の自動再試行を停止します" in record.message]
        assert len(stopped) == 1
        if mode == "uncertain":
            assert "target_generation=G3 target_process=3:new" in stopped[0].message
            assert "reason=EOFError" in stopped[0].message
            assert "ownership=uncertain(" in stopped[0].message
            assert coordinator._pending_restores[identifier] is pending
            assert identifier in coordinator._uncertain
        else:
            assert "target_generation=- target_process=-" in stopped[0].message
            assert "reason=RuntimeError" in stopped[0].message
            assert "ownership=local_confirmed(" in stopped[0].message
        assert coordinator.owns("parent", identifier)
        # 従来の15分再確認時刻（900秒後）を過ぎても同じ移譲の自動再試行を再開しない。  pyfltr: allow-comment
        for _time in (900, 1041, 1500, 3 * 3600):
            await coordinator.tick()
            assert identifier not in coordinator._moving
        assert len(attempts) == 12
        assert sum("再試行を遅らせます" in record.message for record in caplog.records) == 11
        return
    assert attempts == expected
    assert len(terminal) == 1
    assert identifier in terminal[0].message
    assert "target_generation=G3 target_process=3:new" in terminal[0].message
    assert "reason=unsupported_state_enum" in terminal[0].message
    assert "ownership=local_confirmed(" in terminal[0].message
    assert coordinator.owns("parent", identifier)
    if mode == "typed-target-change":
        current = {"generation": "G4", "epoch": 4, "process": "4:new"}
        await coordinator.tick()
        with pytest.raises(service_move_pacing.UnsentMoveFailure):
            await coordinator._moving[identifier]
        assert attempts == [*expected, 600]
    else:
        for _time in (1040, 1041, 3 * 3600):
            recovered = True
            await coordinator.tick()
            assert attempts == expected and identifier not in coordinator._moving


@pytest.mark.parametrize(
    "mode", ["local", "sent", "live-child", "restore-fails", "same-value-error", "save-fails", "pending-result"]
)
@pytest.mark.asyncio
async def test_only_confirmed_local_failure_gains_unsent_evidence(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from agent_toolkit._agents_server import service_rpc
    from agent_toolkit._agents_server.service_move_source import MoveSource

    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch, current=False)
    identifier = session.session_id
    session.status = "completed"
    session.result_delivered = mode != "pending-result"
    monkeypatch.setattr(coordinator, "_client", lambda *_args: None)
    if mode == "live-child":
        session.live_child_session_ids.add("synthetic child")
    restored = AsyncMock(side_effect=EOFError("restore incomplete") if mode == "restore-fails" else None)
    monkeypatch.setattr(coordinator, "_restore_source", restored)
    local_error = ValueError(str(_unsupported_error())) if mode == "same-value-error" else _unsupported_error()
    packet = AsyncMock(return_value={}) if mode == "sent" else AsyncMock(side_effect=local_error)
    monkeypatch.setattr(MoveSource, "packet", packet)
    if mode == "save-fails":
        monkeypatch.setattr(MoveSource, "save_control_state", AsyncMock(side_effect=_unsupported_error()))
    request = AsyncMock(side_effect=_unsupported_error())
    monkeypatch.setattr(service_rpc, "request", request)
    expected = {"restore-fails": EOFError, "same-value-error": ValueError}.get(mode, TypeError)
    with pytest.raises(expected):
        await coordinator.move(identifier)
    restored.assert_awaited_once()
    assert request.await_count == int(mode == "sent")
    failure = coordinator._moving[identifier].exception()
    assert isinstance(failure, service_move_pacing.UnsentMoveFailure) == (mode == "local")


@pytest.mark.parametrize(
    ("error", "traced"), [(KeyError("synthetic resource"), True), (ActionableError("拒否", next_action="照会"), False)]
)
@pytest.mark.asyncio
async def test_only_an_unexpected_move_failure_records_where_it_was_raised(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    traced: bool,
) -> None:
    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch, current=False)
    monkeypatch.setattr(coordinator, "_move", AsyncMock(side_effect=error))
    with pytest.raises(type(error)):
        await coordinator.move(session.session_id)
    coordinator._settle_move_task(session.session_id, coordinator._moving[session.session_id])
    record = next(record for record in caplog.records if "再試行を遅らせます" in record.message)
    assert bool(record.exc_info) == traced
