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
    """試験が自分の差し替えを途中で戻しても、共通の隔離は外れない。  pyfltr: allow-comment"""
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "elsewhere"))
    monkeypatch.undo()
    isolation.assert_development_state_isolated(tmp_path)


def test_import_time_paths_point_to_collection_home(
    pytestconfig: pytest.Config, host_environ: Callable[[], dict[str, str]]
) -> None:
    """収集時にimportした製品モジュールのホーム由来の定数は、実ホームを指さずpytestの一時領域を指す。

    導入処理の試験がCLIを模擬しても、製品が直接読む登録ファイル（`INSTALLED_PLUGINS_PATH`）が実ホームを指すと、
    開発機の導入状態で結果が変わる。
    """
    collection_home = pathlib.Path(pytestconfig.option.basetemp) / "import-time-home"
    host_home = pathlib.Path(host_environ()["USERPROFILE" if sys.platform == "win32" else "HOME"])
    update_log = post_apply._UPDATE_LOG_PATH  # noqa: SLF001
    for path in (claude_common.CLAUDE_HOME, claude_common.INSTALLED_PLUGINS_PATH, update_log, sync_report.REPORT_PATH):
        assert path.is_relative_to(collection_home), path
    assert host_home / ".claude" != claude_common.CLAUDE_HOME
