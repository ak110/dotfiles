import json
import pathlib

import pytest
from agent_toolkit._agents_server import context_usage, shared_layout, shared_roots, state
from agent_toolkit._common import status_reader
from agent_toolkit._testing import legacy_status_files

_ROOT = pathlib.Path(__file__).resolve().parent
_STATE_CONTRACT = _ROOT / "rust" / "claude-statusline" / "testdata" / "agents_server_state.json"


@pytest.mark.asyncio
async def test_status_file_matches_state_fixture(tmp_path: pathlib.Path) -> None:
    contract = json.loads(_STATE_CONTRACT.read_text(encoding="utf-8"))
    example = contract["example"]["sessions"][0]
    session = state.SessionState(example["session_id"], str(tmp_path))
    session.engine = example["engine"]
    session.model = example["model"]
    session.effort = example["effort"]
    session.fast_mode = example["fast_mode"]
    session.model_type = example["model_type"]
    session.label = example["label"]
    session.announced = True
    context_usage.record_context_usage(session, example["context_tokens"], example["context_window"])
    writer = legacy_status_files.StatusFile(
        {session.session_id: session},
        shared_roots.StatusFileIdentity("root-session", "root.json", "host-session"),
        state_root=tmp_path,
    )

    writer.flush()
    written = json.loads(writer.path.read_text(encoding="utf-8"))

    assert written["version"] == contract["version"]
    assert contract["heartbeat_expiry_seconds"] == status_reader.HEARTBEAT_EXPIRY_SECONDS
    assert sorted(written) == sorted(contract["state_file_keys"])
    assert sorted(written["sessions"][0]) == sorted(contract["session_keys"])


def test_state_directory_layout_matches_state_fixture() -> None:
    contract = json.loads(_STATE_CONTRACT.read_text(encoding="utf-8"))
    directory = shared_layout.status_directory("root-1")
    expected = [("root-1" if part == "<root_session_id>" else part) for part in contract["state_directory"]]

    assert list(directory.parts[-len(expected) :]) == expected
