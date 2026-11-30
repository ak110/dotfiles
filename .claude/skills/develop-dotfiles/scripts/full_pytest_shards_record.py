import json
import os
import tempfile
from pathlib import Path

_outcomes: dict[str, str] = {}


def _write(name, value):
    directory = Path(os.environ["FULL_PYTEST_SHARDS_RECORD"])
    # xdistの各workerが同じ選択を書くため、書きかけを読まれないよう置き換えで書く。  pyfltr: allow-comment
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False, suffix=".tmp") as file:
        json.dump(value, file, ensure_ascii=False)
    os.replace(file.name, directory / name)


def pytest_collection_finish(session):
    _write("selected.json", sorted(item.nodeid for item in session.items))


def pytest_runtest_logreport(report):
    if _outcomes.get(report.nodeid) == "failed":
        return
    if report.failed:
        _outcomes[report.nodeid] = "failed"
    elif report.when == "call" or report.skipped:
        _outcomes[report.nodeid] = report.outcome


def pytest_sessionfinish(session):
    # xdistではworkerの報告が親へ集まるため、親だけが記録する。  pyfltr: allow-comment
    if not hasattr(session.config, "workerinput") and not session.config.option.collectonly:
        _write("outcomes.json", _outcomes)
