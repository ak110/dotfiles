import pathlib

import pytest

from agent_toolkit._testing.posttooluse_support import _run


@pytest.mark.parametrize("payload", ["not json", {"tool_input": {"command": "pytest"}}, {"session_id": "x", "tool_input": {}}])
def test_malformed_input_exits_zero_silently(tmp_path: pathlib.Path, payload):
    result = _run(payload, state_dir=tmp_path)
    assert (result.returncode, result.stdout) == (0, "")
