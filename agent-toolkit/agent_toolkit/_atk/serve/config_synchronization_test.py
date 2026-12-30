import asyncio
import pathlib
import threading

import pytest
import watchdog.events

from agent_toolkit._atk.serve import state


@pytest.mark.asyncio
async def test_state_publishes_only_markdown_change_events(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = [
        ("on_created", watchdog.events.FileCreatedEvent(str(tmp_path / "plans/plan.md")), False),
        ("on_modified", watchdog.events.FileModifiedEvent(str(tmp_path / "attachments/a.md")), False),
        ("on_modified", watchdog.events.FileModifiedEvent(str(tmp_path / "other/2026/12/a.md")), False),
        ("on_opened", watchdog.events.FileOpenedEvent(str(tmp_path / "inbox/entry.md")), False),
        ("on_closed_no_write", watchdog.events.FileClosedNoWriteEvent(str(tmp_path / "inbox/entry.md")), False),
        ("on_created", watchdog.events.FileCreatedEvent(str(tmp_path / "inbox/entry.md")), True),
        ("on_modified", watchdog.events.FileModifiedEvent(str(tmp_path / "inbox/entry.md")), True),
        ("on_deleted", watchdog.events.FileDeletedEvent(str(tmp_path / "inbox/entry.md")), True),
        ("on_created", watchdog.events.FileCreatedEvent(str(tmp_path / "inbox/entry.lock")), False),
        ("on_modified", watchdog.events.FileModifiedEvent(str(tmp_path / "inbox/entry.lock")), False),
        ("on_deleted", watchdog.events.FileDeletedEvent(str(tmp_path / "inbox/entry.lock")), False),
        (
            "on_moved",
            watchdog.events.FileMovedEvent(
                str(tmp_path / "inbox/entry.tmp"),
                str(tmp_path / "inbox/entry.md"),
            ),
            True,
        ),
        (
            "on_moved",
            watchdog.events.FileMovedEvent(
                str(tmp_path / "inbox/entry.md"),
                str(tmp_path / "inbox/entry.tmp"),
            ),
            True,
        ),
        (
            "on_moved",
            watchdog.events.FileMovedEvent(
                str(tmp_path / "inbox/entry.lock"),
                str(tmp_path / "inbox/entry.lock.bak"),
            ),
            False,
        ),
    ]
    for handler_name, event, expected in events:
        current = state.ServeState(tmp_path, debounce_seconds=0)
        current._loop = asyncio.get_running_loop()
        published = threading.Event()
        monkeypatch.setattr(current, "publish", published.set)
        getattr(current, handler_name)(event)
        await asyncio.sleep(0)
        assert published.is_set() is expected


@pytest.mark.asyncio
async def test_sse_multiple_subscribers_and_cleanup(tmp_path: pathlib.Path) -> None:
    current = state.ServeState(tmp_path)
    first, second = await current.subscribe(), await current.subscribe()
    current.publish()
    assert [first.get_nowait(), second.get_nowait()] == ["changed", "changed"]
    await current.unsubscribe(first)
    current.publish()
    assert first.empty()
    assert second.get_nowait() == "changed"


@pytest.mark.asyncio
async def test_sync_results_do_not_push_out_a_change_notice(tmp_path: pathlib.Path) -> None:
    current = state.ServeState(tmp_path)
    queue = await current.subscribe()
    for event in ("changed", "sync-error", "sync-ok"):
        current.publish(event)
    assert [queue.get_nowait(), queue.get_nowait()] == ["changed", "sync-ok"]
