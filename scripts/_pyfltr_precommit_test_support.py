import contextlib
import pathlib
import subprocess
from collections.abc import Generator
from typing import Any

import pyfltr_precommit
import pytest
import verification_records
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git


def _repository(tmp_path: pathlib.Path) -> pathlib.Path:
    repository = init_repository(tmp_path / "repo")
    (repository / "src").mkdir()
    (repository / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    commit_all(repository, "init")
    return repository


_REAL_NETWORK_ISOLATION_PREFIX = pyfltr_precommit._network_isolation_prefix


@pytest.fixture(autouse=True)
def _no_network_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """起動の記録はpyfltrを先頭の引数で見分けるため、名前空間の前置きは専用の試験だけで確かめる。  pyfltr: allow-comment"""
    monkeypatch.setattr(pyfltr_precommit, "_network_isolation_prefix", list)


@pytest.fixture(autouse=True)
def _assume_impact_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """候補のCIの記録照合はverification_records_test.pyで確かめるため、本ファイルの既定では通す。  pyfltr: allow-comment"""
    monkeypatch.setattr(verification_records, "check_integration_impact_record", lambda _root, _base: 0)


@pytest.fixture(autouse=True)
def slot_events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    events: list[str] = []

    @contextlib.contextmanager
    def hold(**kwargs: Any) -> Generator[None]:
        events.append("acquire")
        try:
            yield
        finally:
            events.append("release")

    monkeypatch.setattr(pyfltr_precommit.execution_slot, "hold", hold)
    return events


def _is_whole_tree_lint(args: list[str]) -> bool:
    disabled = args[3].split(",")
    return "pytest" in disabled and not set(pyfltr_precommit._WHOLE_TREE_LINTERS) & set(disabled)


def _record_pyfltr(
    monkeypatch: pytest.MonkeyPatch,
    *,
    lint_code: int = 0,
    pytest_code: int = 0,
    events: list[str] | None = None,
    whole: list[list[str]] | None = None,
) -> list[list[str]]:
    """pyfltrの起動を記録する。全体へかける検査は`launched`でなく`whole`へ入れる。  pyfltr: allow-comment"""
    launched: list[list[str]] = []
    actual_run = subprocess.run
    actual_which = pyfltr_precommit.shutil.which

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if args[0] == "test-pyfltr":
            if not _is_whole_tree_lint(args):
                launched.append(args)
            elif whole is not None:
                whole.append(args)
            if events is not None:
                events.append("launch")
            return subprocess.CompletedProcess(args, lint_code if "pytest" in args[3].split(",") else pytest_code)
        return actual_run(args, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kw: "test-pyfltr" if name == "pyfltr" else actual_which(name, **kw)
    )
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    return launched


def _record_pyfltr_with_env(
    monkeypatch: pytest.MonkeyPatch, events: list[str] | None = None, whole: list[list[str]] | None = None
) -> list[tuple[list[str], dict[str, str] | None]]:
    """pyfltrの起動を環境変数とともに記録する。全体へかける検査は`_record_pyfltr`と同じ。  pyfltr: allow-comment"""
    launched: list[tuple[list[str], dict[str, str] | None]] = []
    actual_run = subprocess.run
    actual_which = pyfltr_precommit.shutil.which

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if args[0] == "test-pyfltr":
            if not _is_whole_tree_lint(args):
                launched.append((args, kwargs.get("env")))
            elif whole is not None:
                whole.append(args)
            if events is not None:
                events.append("launch")
            return subprocess.CompletedProcess(args, 0)
        return actual_run(args, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kw: "test-pyfltr" if name == "pyfltr" else actual_which(name, **kw)
    )
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    return launched


def _layout_repository(tmp_path: pathlib.Path, layout: str) -> tuple[pathlib.Path, str]:
    # togetherは常時対象なし、alwaysは常時対象を収集でき、separateは常時対象がマーカー除外で外れる。  pyfltr: allow-comment
    repo = _repository(tmp_path)
    if layout != "together":
        (repo / "pyproject.toml").write_text(
            '[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n\n'
            '[tool.pytest.ini_options]\naddopts = ["-m", "not browser"]\nmarkers = ["browser: 実ブラウザー"]\n',
            encoding="utf-8",
        )
        mark = "import pytest\n\n\n@pytest.mark.browser\n" if layout == "separate" else ""
        (repo / "scan_invariant_test.py").write_text(f"{mark}def test_scan():\n    pass\n", encoding="utf-8")
        commit_all(repo, "init")
    return repo, run_git(repo, "rev-parse", "HEAD").stdout.strip()
