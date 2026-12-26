import asyncio
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._testing import codex_app_server_support as subject


def _append_ready(log_path: pathlib.Path, thread_id: str, turn_id: str) -> pathlib.Path:
    release = log_path.with_name(f"{turn_id}.release")
    record = {"event": "turn/ready", "thread": thread_id, "turn": turn_id, "release": str(release), "server": 1}
    with log_path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")
    return release


@pytest.mark.asyncio
async def test_complete_turn_waits_for_current_turn_instead_of_releasing_stale_turn(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = subject.FakeAppServer(tmp_path / "events.jsonl")
    read_events = fake.events
    reads: list[str | None] = []

    def events(name: str | None = None) -> list[dict[str, Any]]:
        reads.append(name)
        return read_events(name)

    monkeypatch.setattr(fake, "events", events)
    stale = _append_ready(fake.log_path, "thread-1", "turn-100-1")

    completion = asyncio.create_task(fake.complete_turn("thread-1", "turn-200-1"))
    while len(reads) < 2:
        await asyncio.sleep(0)
    assert not completion.done()
    assert not stale.exists()

    current = _append_ready(fake.log_path, "thread-1", "turn-200-1")
    await completion
    assert current.exists()
    assert not stale.exists()
