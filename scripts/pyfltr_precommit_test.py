import pathlib
import subprocess
from typing import Any

import pyfltr_precommit
import pytest
from _pyfltr_precommit_test_support import _repository
from agent_toolkit._testing.git_repository import commit_all, run_git


@pytest.mark.parametrize(
    ("script", "candidate"),
    [
        ("#!/usr/bin/env bash\nset -euo pipefail\nproducer | grep -qxF token\n", "grep"),
        ("set -o pipefail; producer | grep -m 1 token", "grep"),
        ("set -o pipefail; producer | head -n 10", "head"),
        ("set -o pipefail; producer | grep -F token", None),
        ("set -o pipefail; producer | grep -- -q", None),
        ("set -o pipefail; producer | grep -e -q", None),
        ("set -o pipefail; printf '%s\n' 'producer | head'", None),
        ("set -o pipefail; set +o pipefail; producer | head", None),
    ],
)
def test_main_observes_early_pipe_read_without_changing_exit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    script: str,
    candidate: str | None,
) -> None:
    """候補を実行の失敗とみなさず、pyfltrの終了値をそのまま返す。"""
    monkeypatch.chdir(tmp_path)
    pathlib.Path("script.sh").write_text(script, encoding="utf-8")
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 7))

    assert pyfltr_precommit.main(["script.sh"]) == 7
    diagnostic = capsys.readouterr().err
    assert ("早期終了が重なる候補" in diagnostic) is (candidate is not None)
    if candidate is not None:
        assert f"後段{candidate}" in diagnostic


@pytest.mark.parametrize(
    "change", ("rename", "delete", "unchanged", "uncommitted", "invalid-base", "config-error", "launch-error")
)
def test_review_static_uses_only_existing_committed_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    repo = _repository(tmp_path)
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    old = repo / "src" / "a.py"
    renamed = old.with_name("renamed file.py")
    if change in {"rename", "config-error", "launch-error"}:
        old.rename(renamed)
        commit_all(repo, "改名")
    elif change == "delete":
        old.unlink()
        commit_all(repo, "削除")
    elif change == "uncommitted":
        old.write_text("x = 2\n", encoding="utf-8")
    elif change == "invalid-base":
        base = "unknown-review-base"
    monkeypatch.chdir(repo)
    launched: list[list[str]] = []
    actual_run = subprocess.run
    actual_which = pyfltr_precommit.shutil.which

    def broken_config(*, config_dir: pathlib.Path) -> None:
        raise ValueError(f"{config_dir}: 設定を読めない")

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if args[0] == "test-pyfltr":
            if change == "launch-error":
                raise FileNotFoundError("pyfltrを起動できない")
            launched.append(args)
            return subprocess.CompletedProcess(args, 41)
        return actual_run(args, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kw: "test-pyfltr" if name == "pyfltr" else actual_which(name, **kw)
    )
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    if change == "config-error":
        monkeypatch.setattr(pyfltr_precommit, "load_config", broken_config)

    result = pyfltr_precommit.main(["--review-static", base])

    if change == "rename":
        assert result == 41
        assert len(launched) == 1
        argv = launched[0]
        assert argv[1:3] == ["ci", "--disable"]
        excluded = set(argv[3].split(","))
        assert {"pytest", "ruff-format"} <= excluded
        assert {"ty", "ruff-check"}.isdisjoint(excluded)
        assert argv[-1:] == [str(renamed)]
    else:
        failed = change not in {"delete", "unchanged"}
        assert result == (2 if failed else 0)
        assert not launched
        if failed:
            assert "次の操作:" in capsys.readouterr().err
