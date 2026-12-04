import json
import os
import tempfile
from pathlib import Path

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--full-pytest-shards-record", type=Path)


def pytest_configure(config: pytest.Config) -> None:
    directory = config.getoption("full_pytest_shards_record")
    if directory is not None and not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Recorder(directory))


class _Recorder:
    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._selected: list[str] | None = None
        self._selection_mismatch = False
        self._outcomes: dict[str, str] = {}

    def _write(self, name: str, value: list[str] | dict[str, str]) -> None:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self._directory, delete=False, suffix=".tmp") as file:
            json.dump(value, file, ensure_ascii=False)
        os.replace(file.name, self._directory / name)

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self._selected = [item.nodeid for item in session.items]

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, ids: list[str]) -> None:
        if self._selected is None:
            self._selected = list(ids)
        elif self._selected != ids:
            self._selection_mismatch = True

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if self._outcomes.get(report.nodeid) == "failed":
            return
        if report.failed:
            self._outcomes[report.nodeid] = "failed"
        elif report.when == "call" or report.skipped:
            self._outcomes[report.nodeid] = report.outcome

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if self._selected is None or self._selection_mismatch:
            return
        self._write("selected.json", sorted(self._selected))
        if not session.config.option.collectonly:
            self._write("outcomes.json", self._outcomes)
