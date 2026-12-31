import json
import os
import pathlib
import shlex
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import _pyfltr_precommit_static
import pyfltr_precommit
import pytest
import verification_records
from _pyfltr_precommit_test_support import _assume_impact_recorded as _assume_impact_recorded
from _pyfltr_precommit_test_support import _layout_repository as _layout_repository
from _pyfltr_precommit_test_support import _record_pyfltr as _record_pyfltr
from _pyfltr_precommit_test_support import _record_pyfltr_with_env as _record_pyfltr_with_env
from _pyfltr_precommit_test_support import _repository as _repository
from _pyfltr_precommit_test_support import slot_events as slot_events
from agent_toolkit._testing.git_repository import commit_all, run_git
from pyfltr.command.targets import filter_by_globs
from pyfltr.config.config import load_config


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
        assert {"pytest", "ruff-format", "ty"} <= excluded
        assert "ruff-check" not in excluded
        assert argv[-1:] == [str(renamed)]
    elif change == "delete":
        assert result == 41
        [typed] = launched
        assert "ty" not in typed[3].split(",")
        assert not [path for path in typed if path.startswith(str(repo))]
    else:
        failed = change != "unchanged"
        assert result == (2 if failed else 0)
        assert not launched
        if failed:
            assert "次の操作:" in capsys.readouterr().err


@pytest.mark.parametrize("configured", [None, "10"])
def test_review_static_types_whole_repository_and_runs_changed_and_always_target_tests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slot_events: list[str], configured: str | None
) -> None:
    repo = _repository(tmp_path)
    (repo / "pyproject.toml").write_text('[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n', encoding="utf-8")
    (repo / "scan_invariant_test.py").write_text("def test_scan():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "changed_test.py").write_text("def test_changed():\n    pass\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    if configured is None:
        monkeypatch.delenv("PYTEST_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("PYTEST_TIMEOUT", configured)
    whole: list[list[str]] = []
    launched = _record_pyfltr_with_env(monkeypatch, slot_events, whole)

    assert pyfltr_precommit.main(["--review-static", base]) == 0

    assert slot_events == ["acquire", "launch", "launch", "launch", "release"]
    (lint, lint_env), (tests, tests_env) = launched
    [typed] = whole
    commands = set(load_config(config_dir=repo).commands)
    assert {"ty", "arid", "pytest"} <= set(lint[3].split(","))
    assert [path for path in lint if path.startswith(str(repo))] == [str(repo / "changed_test.py"), str(repo / "src" / "a.py")]
    assert set(typed[3].split(",")) == commands - {"ty", "arid"}
    assert not [path for path in typed if path.startswith(str(repo))]
    assert set(tests[3].split(",")) == commands - {"pytest"}
    assert [path for path in tests if path.startswith(str(repo))] == [
        str(repo / "changed_test.py"),
        str(repo / "scan_invariant_test.py"),
    ]
    assert lint_env is None
    assert tests_env is not None and tests_env["PYTEST_TIMEOUT"] == (configured or "60")

    previous = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(pyfltr_precommit.verification_records, "previous_review_static_head", lambda _root, _base: previous)
    (repo / "src" / "a.py").unlink()
    commit_all(repo, "削除")
    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert len(whole) == 2
    assert str(repo / "scan_invariant_test.py") in launched[-1][0]


@pytest.mark.parametrize("failing", ["lint", "ty"])
def test_review_static_stops_at_the_first_failing_stage(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    repo = _repository(tmp_path)
    (repo / "pyproject.toml").write_text('[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n', encoding="utf-8")
    (repo / "scan_invariant_test.py").write_text("def test_scan():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    launched: list[list[str]] = []
    actual_run = subprocess.run
    actual_which = pyfltr_precommit.shutil.which

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if args[0] == "test-pyfltr":
            launched.append(args)
            stage = "ty" if "ty" not in args[3].split(",") else "lint"
            return subprocess.CompletedProcess(args, 3 if stage == failing and "pytest" in args[3].split(",") else 0)
        return actual_run(args, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kw: "test-pyfltr" if name == "pyfltr" else actual_which(name, **kw)
    )
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)

    assert pyfltr_precommit.main(["--review-static", base]) == 3
    assert len(launched) == (1 if failing == "lint" else 2)


def test_review_static_summarizes_what_ran_and_why_it_failed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repository(tmp_path)
    (repo / "pyproject.toml").write_text('[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n', encoding="utf-8")
    (repo / "scan_invariant_test.py").write_text("def test_scan():\n    pass\n", encoding="utf-8")
    base = commit_all(repo, "init")
    (repo / "changed_test.py").write_text("def test_one():\n    pass\n\n\ndef test_two():\n    pass\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    # pyfltr 3.38.0が`--output-format=jsonl`で出した行から、要る欄だけを残した。 pyfltr: allow-comment(外部制約)
    typos = {"kind": "command", "command": "typos", "status": "succeeded", "diagnostics": 0, "rc": 0}
    warned = [
        {"kind": "diagnostic", "command": "colloquial-check", "file": "a.md", "messages": [{"line": 3, "msg": "口語の語"}]},
        {"kind": "command", "command": "colloquial-check", "status": "warning", "diagnostics": 1, "rc": 1},
    ]
    broken = [
        {
            "kind": "diagnostic",
            "command": "ty",
            "file": "b.py",
            "messages": [{"line": 5, "severity": "error", "msg": "型が違う"}],
        },
        {"kind": "command", "command": "ty", "status": "failed", "diagnostics": 1, "rc": 1},
    ]
    failing = ""
    actual_run = subprocess.run
    actual_which = pyfltr_precommit.shutil.which

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if args[0] != "test-pyfltr":
            return actual_run(args, check=kwargs.pop("check", False), **kwargs)
        disabled = args[3].split(",")
        if "pytest" not in disabled:
            [report] = [arg.removeprefix("--pytest-args=") for arg in args if arg.startswith("--pytest-args=")]
            tests = [arg for arg in args if arg.startswith(str(repo))]
            argv = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *shlex.split(report), *tests]
            return actual_run(argv, **kwargs)
        rows = [typos, *warned] if "ty" in disabled else broken if failing == "ty" else []
        kwargs["stdout"].write("".join(f"{json.dumps(row, ensure_ascii=False)}\n" for row in rows).encode())
        return subprocess.CompletedProcess(args, 1 if rows is broken else 0)

    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kw: "test-pyfltr" if name == "pyfltr" else actual_which(name, **kw)
    )
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)

    assert pyfltr_precommit.main(["--review-static", base, "--whole"]) == 0
    out = capsys.readouterr().out
    assert "typos" in out and "a.md:3: 口語の語" in out and '"kind"' not in out
    assert "changed_test.py 2件" in out and "1ファイル 1件" in out
    log = pathlib.Path(out.rpartition("詳細ログ: ")[2].strip())
    assert '"command": "typos"' in log.read_text(encoding="utf-8")

    failing = "ty"
    assert pyfltr_precommit.main(["--review-static", base, "--whole"]) == 1
    out = capsys.readouterr().out
    assert "b.py:5: 型が違う" in out and "試験: 実行していない" in out and "詳細ログ: " in out

    failing = ""
    (repo / "scan_invariant_test.py").write_text('def test_scan():\n    assert False, "壊れた"\n', encoding="utf-8")
    commit_all(repo, "break")
    assert pyfltr_precommit.main(["--review-static", base, "--whole"]) == 1
    out = capsys.readouterr().out
    assert "scan_invariant_test.py::test_scan" in out and "壊れた" in out


def test_review_static_stops_before_lint_when_reference_to_removed_name_remains(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], slot_events: list[str]
) -> None:
    repo = _repository(tmp_path)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "a.py").write_text("def handler():\n    pass\n", encoding="utf-8")
    (repo / "src" / "b_test.py").write_text(
        'from src import a\n\n\ndef test_b(monkeypatch):\n    monkeypatch.setattr(a, "handler", None)\n', encoding="utf-8"
    )
    base = commit_all(repo, "init")
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    commit_all(repo, "remove")
    monkeypatch.chdir(repo)
    launched = _record_pyfltr(monkeypatch, events=slot_events)

    assert pyfltr_precommit.main(["--review-static", base]) == 1

    assert not launched
    out = capsys.readouterr().out
    assert "src/b_test.py:5" in out and "removed_names_check" in out and "詳細ログ: " in out


@pytest.mark.parametrize("test_changed", [False, True])
def test_integration_lints_importing_tests_but_runs_only_changed_tests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, test_changed: bool
) -> None:
    repo = _repository(tmp_path)
    files = {
        "pkg/__init__.py": "",
        "pkg/core.py": "x = 1\n",
        "pkg/core_test.py": "from pkg import core\n",
        "pkg/relative_test.py": "from . import core\n",
        "pkg/mention_test.py": 'text = "core"\n',
        "tools/helper.py": "y = 1\n",
        "tools/helper_test.py": "def test():\n    import helper\n",
        "unrelated_test.py": "import json\n",
    }
    for name, text in files.items():
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    for name in ("pkg/core.py", "tools/helper.py"):
        (repo / name).write_text("z = 2\n", encoding="utf-8")
    if test_changed:
        (repo / "pkg/core_test.py").write_text("from pkg import core\n\n\ndef test():\n    pass\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    whole: list[list[str]] = []
    launched = _record_pyfltr(monkeypatch, whole=whole)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0

    def targets(argv: list[str]) -> set[str]:
        return {pathlib.Path(path).relative_to(repo).as_posix() for path in argv if path.startswith(str(repo))}

    lint = launched[0]
    assert {"ruff-format", "pytest", "arid", "ty"} <= set(lint[3].split(","))
    [whole_lint] = whole
    assert not targets(whole_lint)
    assert targets(lint) == {
        "pkg/core.py",
        "tools/helper.py",
        "pkg/core_test.py",
        "pkg/relative_test.py",
        "tools/helper_test.py",
    }
    if not test_changed:
        assert launched == [lint]
        return
    _, tests = launched
    assert "pytest" not in tests[3].split(",")
    assert targets(tests) == {"pkg/core_test.py"}


@pytest.mark.parametrize("mode", ["--integration", "--review-static"])
def test_duplicate_with_unchanged_file_fails_static_checks(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    repo = _repository(tmp_path)
    body = "".join(f"    total = total * {index} + values[{index}]\n" for index in range(12))
    function = "def {}(values):\n    total = 0\n" + body + "    return total\n"
    (repo / "pyproject.toml").write_text("[tool.arid]\nmin-lines = 10\n", encoding="utf-8")
    (repo / "src" / "support.py").write_text(function.format("combine"), encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "src" / "added.py").write_text(function.format("combine_again"), encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    arid = pathlib.Path(sys.executable).with_name("arid")
    actual_run = subprocess.run
    actual_which = pyfltr_precommit.shutil.which
    outputs: list[str] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if args[0] != "test-pyfltr":
            return actual_run(args, check=kwargs.pop("check", False), **kwargs)
        if "arid" in args[3].split(","):
            return subprocess.CompletedProcess(args, 0)
        targets = [path for path in args if path.startswith(str(repo))] or ["."]
        result = actual_run([str(arid), *targets], cwd=repo, capture_output=True, text=True, check=False)
        outputs.append(result.stdout)
        return subprocess.CompletedProcess(args, result.returncode)

    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kw: "test-pyfltr" if name == "pyfltr" else actual_which(name, **kw)
    )
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)

    slot = ["--verification-manages-slot"] if mode == "--integration" else []
    assert pyfltr_precommit.main([*slot, mode, base]) != 0
    assert "DUP001" in outputs[-1]
    assert "support.py" in outputs[-1] and "added.py" in outputs[-1]


@pytest.mark.parametrize("collection", ["ok", "error"])
def test_integration_runs_marker_deselected_tests_separately(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, collection: str
) -> None:
    repo = _repository(tmp_path)
    (repo / "pytest.ini").write_text(
        '[pytest]\naddopts = -m "not browser"\nmarkers =\n    browser: 実ブラウザー\n', encoding="utf-8"
    )
    commit_all(repo, "設定")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    browser = "import pytest\n\n\n@pytest.mark.browser\ndef test_browser():\n    pass\n"
    files = {
        "browser_only_test.py": browser,
        "mixed_test.py": browser + "\n\ndef test_plain():\n    pass\n",
        "empty_test.py": "x = 1\n",
    }
    if collection == "error":
        files["broken_test.py"] = "def test(:\n"
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    commit_all(repo, "試験")
    monkeypatch.chdir(repo)
    launched = _record_pyfltr(monkeypatch)

    assert pyfltr_precommit.main(["--integration", base]) == 0

    def targets(argv: list[str]) -> set[str]:
        return {pathlib.Path(path).relative_to(repo).as_posix() for path in argv if path.startswith(str(repo))}

    if collection == "error":
        lint, tests, marked = launched
        assert "pytest" in lint[3].split(",") and "pytest" not in tests[3].split(",")
        assert targets(lint) == targets(tests) == set(files)
        assert targets(marked) == {"browser_only_test.py", "mixed_test.py"}
        return
    lint, tests, marked = launched
    assert "pytest" in lint[3].split(",")
    assert targets(lint) == set(files)
    assert set(tests[3].split(",")) == {name for name in load_config(config_dir=repo).commands if name != "pytest"}
    assert targets(tests) == {"mixed_test.py", "empty_test.py"}
    assert targets(marked) == {"browser_only_test.py", "mixed_test.py"}


def test_integration_selects_tests_through_support_modules_snippets_and_scripts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path)
    (repo / "pytest.ini").write_text(
        '[pytest]\naddopts = -m "not browser and not perf_controls"\nmarkers =\n    browser: 画面\n    perf_controls: 性能\n',
        encoding="utf-8",
    )
    mark = "import pytest\n\n\n@pytest.mark.{}\ndef test_marked():\n    pass\n"
    files = {
        "core.py": "x = 1\n",
        "mid.py": "import core\n",
        "inner_support.py": "import core\n",
        "outer_support.py": "import inner_support\n",
        "core_support.py": "import core\n",
        "runner_support.py": 'import pathlib\n\nSCRIPT = pathlib.Path(__file__).with_name("scenario.py")\n',
        "scenario.py": "def run():\n    import core\n",
        "via_support_test.py": "import core_support\n\n\ndef test():\n    pass\n",
        "two_hops_test.py": "import outer_support\n\n\ndef test():\n    pass\n",
        "via_production_test.py": "import mid\n\n\ndef test():\n    pass\n",
        "snippet_test.py": 'CODE = "from core import x\\nprint(x)"\n\n\ndef test():\n    pass\n',
        "module_arg_test.py": 'ARGV = ["-m", "pkg.core"]\n\n\ndef test():\n    pass\n',
        "perf_test.py": "import runner_support\n\n" + mark.format("perf_controls"),
        "browser_direct_test.py": "import core\n\n" + mark.format("browser"),
        "browser_support_test.py": "import core_support\n\n" + mark.format("browser"),
        "mixed_support_test.py": "import core_support\n\n"
        + mark.format("browser")
        + "\n\n"
        + mark.format("perf_controls").replace("test_marked", "test_perf"),
    }
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "core.py").write_text("y = 1\n", encoding="utf-8")
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "core.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "pkg" / "core.py").write_text("y = 2\n", encoding="utf-8")
    for name in ("via_support_test.py", "browser_direct_test.py", "browser_support_test.py"):
        (repo / name).write_text(files[name] + "\n# 変更\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    launched = _record_pyfltr_with_env(monkeypatch)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0

    def targets(argv: list[str]) -> set[str]:
        return {pathlib.Path(path).relative_to(repo).as_posix() for path in argv if path.startswith(str(repo))}

    (lint, _), (tests, _), (marked, marked_env) = launched
    selected = {
        "mixed_support_test.py",
        "via_support_test.py",
        "snippet_test.py",
        "module_arg_test.py",
        "perf_test.py",
        "browser_direct_test.py",
        "browser_support_test.py",
    }
    assert targets(lint) == {"core.py", "pkg/core.py", *selected}
    assert targets(tests) == {"via_support_test.py"}
    assert targets(marked) == {"browser_direct_test.py", "browser_support_test.py"}
    assert marked_env is not None and '"-m=browser or perf_controls"' in marked_env["PYTEST_ADDOPTS"]


@pytest.mark.parametrize("invariant", ["selected", "deselected"])
def test_integration_runs_always_target_tests_even_when_unchanged(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, invariant: str
) -> None:
    repo = _repository(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n\n'
        '[tool.pytest.ini_options]\naddopts = ["-m", "not browser"]\nmarkers = ["browser: 実ブラウザー"]\n',
        encoding="utf-8",
    )
    (repo / "checks").mkdir()
    mark = "import pytest\n\n\n@pytest.mark.browser\n" if invariant == "deselected" else ""
    (repo / "checks" / "scan_invariant_test.py").write_text(f"{mark}def test_scan():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "src" / "a_test.py").write_text("from src import a\n\n\ndef test_a():\n    pass\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    launched = _record_pyfltr(monkeypatch)

    assert pyfltr_precommit.main(["--integration", base]) == 0

    changed = [str(repo / "src" / "a.py"), str(repo / "src" / "a_test.py")]
    if invariant == "selected":
        lint, tests = launched
        assert "pytest" in lint[3].split(",") and "--no-always-targets" in lint
        assert "pytest" not in tests[3].split(",") and "--no-always-targets" not in tests
        assert [path for path in lint if path.startswith(str(repo))] == changed
        assert [path for path in tests if path.startswith(str(repo))] == [str(repo / "src" / "a_test.py")]
        return
    lint, tests = launched
    assert "--no-always-targets" in lint and "--no-always-targets" in tests
    assert "pytest" in lint[3].split(",")
    assert [path for path in lint if path.startswith(str(repo))] == changed
    assert set(tests[3].split(",")) == {name for name in load_config(config_dir=repo).commands if name != "pytest"}
    assert [path for path in tests if path.startswith(str(repo))] == [str(repo / "src" / "a_test.py")]


@pytest.mark.parametrize("outside", ["marked", "mentioned"])
def test_integration_after_ci_success_runs_only_marked_tests_no_ci_job_runs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slot_events: list[str], outside: str
) -> None:
    repo = _repository(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = ["-m", "not browser"]\nmarkers = ["browser: 実ブラウザー"]\n', encoding="utf-8"
    )
    base = commit_all(repo, "init")
    marked = "import pytest\n\n\n@pytest.mark.browser\ndef test_screen():\n    pass\n"
    serve = "agent-toolkit/agent_toolkit/_atk/serve/browser_x_test.py"
    plain = "def test_a():\n    assert 'browser'\n"
    for name, text in ((serve, marked), ("src/outside_test.py", marked if outside == "marked" else plain)):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    verification_records.record_impact_success(repo, commit_all(repo, "change"))
    monkeypatch.chdir(repo)
    launched = _record_pyfltr(monkeypatch, events=slot_events)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0

    if outside == "mentioned":
        assert not launched
        assert not slot_events
        return
    [tests] = launched
    assert "pytest" not in tests[3].split(",")
    assert [path for path in tests if path.startswith(str(repo))] == [str(repo / "src/outside_test.py")]
    assert slot_events == ["acquire", "launch", "release"]


@pytest.mark.parametrize("configured", [None, "10"])
@pytest.mark.parametrize("layout", ["together", "always", "separate"])
def test_integration_gives_pytest_the_integration_timeout_unless_configured(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, configured: str | None, layout: str
) -> None:
    repo, base = _layout_repository(tmp_path, layout)
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "src" / "a_test.py").write_text("from src import a\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    if configured is None:
        monkeypatch.delenv("PYTEST_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("PYTEST_TIMEOUT", configured)
    outside = set() if layout == "always" else {str(repo / "scan_invariant_test.py")}
    monkeypatch.setattr(
        pyfltr_precommit, "_collected_files", lambda _root, paths, options: set(paths) - (set() if options else outside)
    )
    launched = _record_pyfltr_with_env(monkeypatch)

    assert pyfltr_precommit.main(["--integration", base]) == 0

    def effective(env: dict[str, str] | None) -> str | None:
        return (os.environ if env is None else env).get("PYTEST_TIMEOUT")

    expected = configured or "60"
    with_pytest = [env for argv, env in launched if "pytest" not in argv[3].split(",")]
    assert [effective(env) for env in with_pytest] == [expected]
    without_pytest = [env for argv, env in launched if "pytest" in argv[3].split(",")]
    assert len(without_pytest) == 1
    assert all(env is None for env in without_pytest)
    assert os.environ.get("PYTEST_TIMEOUT") == configured


def test_claude_plugin_validate_targets_include_hooks_dts_and_script_resolves_manifest(tmp_path: pathlib.Path) -> None:
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    config = pyfltr_precommit.load_config(config_dir=repo_root)
    plugin_validate = config.commands["claude-plugin-validate"]
    assert "agent-toolkit/hooks/*.d.ts" in plugin_validate.targets
    assert "claude-plugin-validate" not in config.values.get("fast-commands", [])
    if os.name == "nt":
        return

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "calls.txt"
    claude = fake_bin / "claude"
    claude.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{log}"\n', encoding="utf-8")
    claude.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    result = subprocess.run(
        [
            "bash",
            str(repo_root / "scripts/validate-claude-plugins.sh"),
            "agent-toolkit/hooks/state.d.ts",
            "agent-toolkit/.claude-plugin/plugin.json",
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["plugin validate --strict agent-toolkit/.claude-plugin/plugin.json"]


@pytest.mark.parametrize("build", [_pyfltr_precommit_static.static_environment, pyfltr_precommit._integration_test_environment])
def test_child_environments_drop_a_distribution_pythonpath(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[], dict[str, str]]
) -> None:
    distribution = tmp_path / "plugin-input" / "agent-toolkit"
    (distribution / "agent_toolkit").mkdir(parents=True)
    (distribution / "agent_toolkit/__init__.py").write_text("", encoding="utf-8")
    worktree = tmp_path / "worktree"
    inside = worktree / "agent-toolkit"
    (inside / "agent_toolkit").mkdir(parents=True)
    (inside / "agent_toolkit/__init__.py").write_text("", encoding="utf-8")
    monkeypatch.chdir(worktree)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(distribution), str(tmp_path / "other"), str(inside)]))
    environment = build()
    assert environment["PYTHONPATH"] == os.pathsep.join([str(tmp_path / "other"), str(inside)])


def test_repository_always_targets_include_invariants_result_kinds_and_hook_budgets() -> None:
    root = pathlib.Path(__file__).resolve().parent.parent
    patterns = load_config(config_dir=root).values["pytest-always-targets"]
    toolkit = root / "agent-toolkit" / "agent_toolkit"
    selected = [pathlib.Path(path) for path in pyfltr_precommit._always_tests(root, patterns)]
    assert {path for path in selected if not path.name.endswith("_invariant_test.py")} == {
        toolkit / "atk_help_test.py",
        toolkit / "hook_budget_test.py",
        toolkit / "_hooks" / "output_budget_test.py",
        toolkit / "_atk" / "serve" / "assets_style_tokens_test.py",
        toolkit / "_atk" / "serve" / "assets_layout_guard_test.py",
    }
    tracked = [root / name for name in run_git(root, "ls-files", "*_test.py").stdout.split()]
    matched = filter_by_globs([path.relative_to(root) for path in tracked], patterns)
    assert sorted(root / path for path in matched) == sorted(selected)


@pytest.mark.parametrize("os_name", ["posix", "nt"])
def test_whole_tree_linters_enable_filename_omission_override_on_windows(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, os_name: str
) -> None:
    import pyfltr_precommit_fast  # noqa: PLC0415
    from pyfltr.config.model import DEFAULT_CONFIG, command_setting  # noqa: PLC0415

    root = pathlib.Path(__file__).resolve().parent.parent
    config = load_config(config_dir=root)
    fake_exe = tmp_path / "pyfltr.exe"
    fake_exe.write_text("", encoding="utf-8")
    captured: list[tuple[str, list[str] | None, dict[str, str] | None]] = []
    with monkeypatch.context() as patch:
        patch.setattr(pyfltr_precommit.os, "name", os_name)
        patch.setattr(
            pyfltr_precommit,
            "_run_pyfltr",
            lambda _root, exe, _excluded, _paths, *, env=None, prefix=None, **_kw: captured.append((exe, prefix, env)) or 0,
        )
        assert pyfltr_precommit._run_whole_tree_linters(tmp_path, str(fake_exe), config) == 0

    [(exe, prefix, env)] = captured
    if os_name == "nt":
        assert exe == str(pathlib.Path(pyfltr_precommit.__file__).with_name("pyfltr_precommit_fast.py"))
        assert prefix == [pyfltr_precommit.sys.executable]
        assert env is not None and env[pyfltr_precommit.WHOLE_TREE_ENV] == "1"
    else:
        assert exe == str(fake_exe)
        assert prefix is None
        assert env is None

    for key in ("ty-pass-filenames", "arid-pass-filenames", "arid-args"):
        if key in DEFAULT_CONFIG:
            monkeypatch.setitem(DEFAULT_CONFIG, key, DEFAULT_CONFIG[key])
        else:
            monkeypatch.setitem(DEFAULT_CONFIG, key, True)
            monkeypatch.delitem(DEFAULT_CONFIG, key)
    pyfltr_precommit_fast._enable_whole_tree_mode()
    reloaded = load_config(config_dir=root)
    assert command_setting(reloaded.values, "ty", "pass-filenames", True) is False
    assert command_setting(reloaded.values, "arid", "pass-filenames", True) is False
    assert reloaded.values["arid-args"] == []


def test_comment_check_rejects_listing_checks(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        pyfltr_precommit.main(["--comment-check", "--list-checks", __file__])
    assert exc_info.value.code == 2
    assert "--comment-check" in capsys.readouterr().err
