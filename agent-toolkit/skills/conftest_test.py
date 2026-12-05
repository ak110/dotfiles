import pathlib

from agent_toolkit._testing import isolation


def test_development_state_isolated_by_default(tmp_path: pathlib.Path) -> None:
    isolation.assert_development_state_isolated(tmp_path)
