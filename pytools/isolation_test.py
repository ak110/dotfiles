import pathlib
import sys
from collections.abc import Callable

import pytest
from agent_toolkit._testing import isolation

from pytools import post_apply
from pytools._internal import claude_common, sync_report


def test_development_state_isolated_by_default(tmp_path: pathlib.Path) -> None:
    isolation.assert_development_state_isolated(tmp_path)


def test_isolation_survives_monkeypatch_undo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "elsewhere"))
    monkeypatch.undo()
    isolation.assert_development_state_isolated(tmp_path)


def test_import_time_paths_point_to_collection_home(
    pytestconfig: pytest.Config, host_environ: Callable[[], dict[str, str]]
) -> None:
    collection_home = pathlib.Path(pytestconfig.option.basetemp) / "import-time-home"
    host_home = pathlib.Path(host_environ()["USERPROFILE" if sys.platform == "win32" else "HOME"])
    update_log = post_apply._UPDATE_LOG_PATH  # noqa: SLF001
    for path in (claude_common.CLAUDE_HOME, claude_common.INSTALLED_PLUGINS_PATH, update_log, sync_report.REPORT_PATH):
        assert path.is_relative_to(collection_home), path
    assert host_home / ".claude" != claude_common.CLAUDE_HOME
