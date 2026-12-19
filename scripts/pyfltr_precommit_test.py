import contextlib
import json
import os
import pathlib
import subprocess
import sys
from collections.abc import Generator
from typing import Any

import pyfltr_precommit
import pytest
import verification_records
from _pyfltr_precommit_test_support import _repository
from agent_toolkit._common import delegated_session
from agent_toolkit._testing.git_repository import commit_all, run_git
from pyfltr.command.targets import filter_by_globs
from pyfltr.config.config import load_config

_REAL_NETWORK_ISOLATION_PREFIX = pyfltr_precommit._network_isolation_prefix


@pytest.fixture(autouse=True)
def _no_network_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """起動の記録はpyfltrを先頭の引数で見分けるため、名前空間の前置きは専用の試験だけで確かめる。  pyfltr: allow-comment"""
    monkeypatch.setattr(pyfltr_precommit, "_network_isolation_prefix", list)


@pytest.fixture(autouse=True)
def _assume_impact_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """候補のCIの記録照合はverification_records_test.pyで確かめるため、本ファイルの既定では通す。  pyfltr: allow-comment"""
    monkeypatch.setattr(verification_records, "has_impact_success", lambda _root, _head: True)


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
def test_review_static_types_whole_repository_and_runs_always_target_tests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slot_events: list[str], configured: str | None
) -> None:
    repo = _repository(tmp_path)
    (repo / "pyproject.toml").write_text('[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n', encoding="utf-8")
    (repo / "scan_invariant_test.py").write_text("def test_scan():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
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
    assert [path for path in lint if path.startswith(str(repo))] == [str(repo / "src" / "a.py")]
    assert set(typed[3].split(",")) == commands - {"ty", "arid"}
    assert not [path for path in typed if path.startswith(str(repo))]
    assert set(tests[3].split(",")) == commands - {"pytest"}
    assert [path for path in tests if path.startswith(str(repo))] == [str(repo / "scan_invariant_test.py")]
    assert lint_env is None
    assert tests_env is not None and tests_env["PYTEST_TIMEOUT"] == (configured or "60")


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
    assert "src/b_test.py:5" in capsys.readouterr().out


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
        return {str(pathlib.Path(path).relative_to(repo)) for path in argv if path.startswith(str(repo))}

    # lintはimportで選んだ試験まで広げ、pytestは変わった試験だけを実行する。  pyfltr: allow-comment
    lint = launched[0]
    assert {"ruff-format", "pytest", "arid", "ty"} <= set(lint[3].split(","))
    # aridとtyは変更していないファイルとの関係を見るため、対象を渡さずに作業ツリー全体へかける。  pyfltr: allow-comment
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
    """変更したファイルと変更していないファイルの間の重複を、実際のaridで見つけて失敗にする。

    09c5cdff5では、足した試験の11行が変更していない共通の補助と重複し、変更ファイルだけにかけたaridを通った。
    pyfltr: allow-comment
    """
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
        # pyfltrは対象が無ければ作業ツリー全体を渡す。aridだけを実物で実行する。  pyfltr: allow-comment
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
        return {str(pathlib.Path(path).relative_to(repo)) for path in argv if path.startswith(str(repo))}

    if collection == "error":
        # 収集できない時は判定をpyfltrのpytestへ任せ、lintの後のpytestへ全ファイルを渡す。  pyfltr: allow-comment
        lint, tests, marked = launched
        assert "pytest" in lint[3].split(",") and "pytest" not in tests[3].split(",")
        assert targets(lint) == targets(tests) == set(files)
        # 印を持ちうるファイルだけを収集するため、壊れた試験は印の試験の選定を妨げない。  pyfltr: allow-comment
        assert targets(marked) == {"browser_only_test.py", "mixed_test.py"}
        return
    lint, tests, marked = launched
    assert "pytest" in lint[3].split(",")
    assert targets(lint) == set(files)
    assert set(tests[3].split(",")) == {name for name in load_config(config_dir=repo).commands if name != "pytest"}
    assert targets(tests) == {"mixed_test.py", "empty_test.py"}
    # 変わった画面試験は、既定の-mで外れる分を印を含めた3回目のpytestで実行する。  pyfltr: allow-comment
    assert targets(marked) == {"browser_only_test.py", "mixed_test.py"}


def test_integration_selects_tests_through_support_modules_snippets_and_scripts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path)
    (repo / "pytest.ini").write_text(
        '[pytest]\naddopts = -m "not browser and not perf_controls and not live_agents"\n'
        "markers =\n    browser: 画面\n    perf_controls: 性能\n    live_agents: 実backend\n",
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
        "live_test.py": "import core\n\n" + mark.format("live_agents"),
        "mixed_support_test.py": "import core_support\n\n"
        + mark.format("browser")
        + "\n\n"
        + mark.format("perf_controls").replace("test_marked", "test_perf"),
        "browser_live_test.py": "import core\nimport pytest\n\n\n"
        "@pytest.mark.browser\n@pytest.mark.live_agents\ndef test_both():\n    pass\n",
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
    # 変わった試験は、補助を経て選ばれる試験でも印付きの試験を含めて実行する。  pyfltr: allow-comment
    for name in ("via_support_test.py", "browser_direct_test.py", "browser_support_test.py"):
        (repo / name).write_text(files[name] + "\n# 変更\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    launched = _record_pyfltr_with_env(monkeypatch)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0

    def targets(argv: list[str]) -> set[str]:
        return {str(pathlib.Path(path).relative_to(repo)) for path in argv if path.startswith(str(repo))}

    (lint, _), (tests, _), (marked, marked_env) = launched
    selected = {
        "mixed_support_test.py",
        "browser_live_test.py",
        "via_support_test.py",
        "snippet_test.py",
        "module_arg_test.py",
        "perf_test.py",
        "browser_direct_test.py",
        "browser_support_test.py",
        "live_test.py",
    }
    assert targets(lint) == {"core.py", "pkg/core.py", *selected}
    # importで選んだが変わっていない試験は、pytestにも印付きの試験にも渡さない（push後のCIが実行する）。  pyfltr: allow-comment
    assert targets(tests) == {"via_support_test.py"}
    assert targets(marked) == {"browser_direct_test.py", "browser_support_test.py"}
    assert marked_env is not None and '"-m=(browser or perf_controls) and not live_agents"' in marked_env["PYTEST_ADDOPTS"]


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
        # 常時対象の試験が選ばれれば、lintの後のpytestで常時対象の追加をpyfltrに任せる。  pyfltr: allow-comment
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


@pytest.mark.parametrize("layout", ["together", "always", "separate"])
def test_integration_does_not_start_pytest_when_lint_fails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slot_events: list[str], layout: str
) -> None:
    repo, base = _layout_repository(tmp_path, layout)
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "src" / "a_test.py").write_text("from src import a\n\n\ndef test_a():\n    pass\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    collected: list[list[str]] = []
    monkeypatch.setattr(pyfltr_precommit, "_collected_files", lambda root, tests, extra: collected.append(tests) or {*tests})
    launched = _record_pyfltr(monkeypatch, lint_code=1, events=slot_events)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 1

    [lint] = launched
    assert "pytest" in lint[3].split(",")
    assert not collected
    assert slot_events == ["acquire", "launch", "release"]


@pytest.mark.parametrize("marked", [False, True])
def test_integration_requests_priority_only_for_ci_fix_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slot_events: list[str], marked: bool
) -> None:
    """`atk lane integrate`がCI修正担当の印を渡した統合時検証だけが、共有の実行枠を優先で取る。  pyfltr: allow-comment"""
    repo, base = _layout_repository(tmp_path, "together")
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    if marked:
        monkeypatch.setenv(delegated_session.SLOT_PRIORITY_ENV, "1")
    else:
        monkeypatch.delenv(delegated_session.SLOT_PRIORITY_ENV, raising=False)
    priorities: list[bool] = []

    @contextlib.contextmanager
    def hold(**kwargs: Any) -> Generator[None]:
        priorities.append(kwargs["priority"])
        yield

    monkeypatch.setattr(pyfltr_precommit.execution_slot, "hold", hold)
    _record_pyfltr(monkeypatch, lint_code=1, events=slot_events)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 1
    assert priorities == [marked]


def test_integration_holds_one_slot_and_collects_only_always_targets(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slot_events: list[str]
) -> None:
    repo = _repository(tmp_path)
    (repo / "pyproject.toml").write_text('[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n', encoding="utf-8")
    (repo / "scan_invariant_test.py").write_text("def test_scan():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "src" / "a_test.py").write_text("from src import a\n\n\ndef test_a():\n    pass\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    collected: list[list[str]] = []
    actual = pyfltr_precommit._collected_files
    monkeypatch.setattr(
        pyfltr_precommit, "_collected_files", lambda root, tests, extra: collected.append(tests) or actual(root, tests, extra)
    )
    launched = _record_pyfltr(monkeypatch, events=slot_events, whole=[])

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0

    assert collected == [[str(repo / "scan_invariant_test.py")]]
    assert slot_events == ["acquire", "launch", "launch", "launch", "release"]
    lint, tests = launched
    assert "pytest" in lint[3].split(",") and "pytest" not in tests[3].split(",")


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


def test_marked_tests_collection_failure_is_not_treated_as_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    test_file = tmp_path / "perf_test.py"
    test_file.write_text("import pytest\n\n\n@pytest.mark.perf_controls\ndef test_marked():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(pyfltr_precommit, "_collected_files", lambda *_args: None)
    launched: list[list[str]] = []
    monkeypatch.setattr(
        pyfltr_precommit, "_run_pyfltr", lambda _root, _exe, _excluded, targets, **_kw: launched.append(targets) or 0
    )

    code = pyfltr_precommit._run_marked_tests(tmp_path, "pyfltr", [], [str(test_file)], label="統合時検証")

    assert code == 1
    assert not launched
    assert "収集できなかった" in capsys.readouterr().err


def test_marked_tests_run_inside_the_network_isolation_prefix(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    test_file = tmp_path / "browser_test.py"
    test_file.write_text("import pytest\n\n\n@pytest.mark.browser\ndef test_marked():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(pyfltr_precommit, "_collected_files", lambda *_args: {str(test_file)})
    monkeypatch.setattr(pyfltr_precommit, "_network_isolation_prefix", lambda: ["isolate", "--"])
    launched: list[list[str]] = []
    monkeypatch.setattr(
        pyfltr_precommit.subprocess,
        "run",
        lambda argv, **_kw: launched.append(argv) or subprocess.CompletedProcess(argv, 0),
    )

    code = pyfltr_precommit._run_marked_tests(tmp_path, "pyfltr", [], [str(test_file)], label="統合時検証")

    assert code == 0
    assert launched[0][:3] == ["isolate", "--", "pyfltr"]


def test_network_isolation_prefix_is_empty_outside_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pyfltr_precommit.sys, "platform", "win32")

    assert _REAL_NETWORK_ISOLATION_PREFIX() == []


def test_network_isolation_prefix_hides_host_interfaces() -> None:
    prefix = _REAL_NETWORK_ISOLATION_PREFIX()
    if not prefix:
        pytest.skip("この環境では非特権のネットワーク名前空間を作れない")

    result = subprocess.run([*prefix, "cat", "/proc/net/dev"], capture_output=True, text=True, check=True, timeout=60)

    interfaces = {line.split(":")[0].strip() for line in result.stdout.splitlines()[2:]}
    assert interfaces == {"lo"}


@pytest.mark.parametrize(
    "case",
    [
        "narrowed",
        "still-failing",
        "other-inputs",
        "premise",
        "same-head",
        "lint-failed",
        "not-completed",
        "no-failed-file",
        "unreadable",
        "maxfail",
        "screen",
    ],
)
def test_integration_narrows_rerun_to_previous_failures_and_later_changed_tests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """前回の失敗した統合時検証を受けた再実行は、条件を満たす時だけpytestを絞る。  pyfltr: allow-comment"""
    repo = _repository(tmp_path)
    test = "def test():\n    pass\n"
    for name in ("a_test.py", "b_test.py", "c_test.py"):
        (repo / "src" / name).write_text(test, encoding="utf-8")
    static = repo / "agent-toolkit/agent_toolkit/_atk/serve/static"
    static.mkdir(parents=True)
    (static / "app.js").write_text("const x = 1;\n", encoding="utf-8")
    (static.parent / "screen_ui_test.py").write_text("def test():\n    _run_node_ui('x')\n", encoding="utf-8")
    if case == "maxfail":
        # 前回の失敗数が上限に達していれば、打ち切りで実行されなかった試験があるとみなす。  pyfltr: allow-comment
        (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = ["--maxfail=1"]\n', encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    for name in ("a.py", "a_test.py", "b_test.py"):
        (repo / "src" / name).write_text(test + "# H1\n", encoding="utf-8")
    first = commit_all(repo, "H1")
    if case != "same-head":
        (repo / "src" / "c_test.py").write_text(test + "# H2\n", encoding="utf-8")
        if case == "premise":
            (repo / "src" / "conftest.py").write_text("", encoding="utf-8")
        if case == "screen":
            # H1から画面のスクリプトが変われば、Nodeの画面試験も再実行の対象へ加える。  pyfltr: allow-comment
            (static / "app.js").write_text("const x = 2;\n", encoding="utf-8")
        commit_all(repo, "H2")
    lint_summary = {"kind": "summary", "exit": 1 if case == "lint-failed" else 0, "completion": "completed"}
    diagnostics = (
        []
        if case == "no-failed-file"
        else [
            {
                "kind": "diagnostic",
                "command": "pytest",
                "file": "src/b_test.py",
                "messages": [{"line": 1, "msg": "test: assert"}],
            }
        ]
    )
    lines = [
        "統合の検証: 入力の同定値 " + ("sha256:other" if case == "other-inputs" else pyfltr_precommit._inputs_identity()),
        {"kind": "header", "commands": ["ruff-format"], "run_id": "LINT"},
        lint_summary,
        {"kind": "header", "commands": list(pyfltr_precommit._WHOLE_TREE_LINTERS), "run_id": "WHOLE"},
        {"kind": "summary", "exit": 0, "completion": "completed"},
        {"kind": "header", "commands": ["pytest"], "run_id": "RUN1"},
        *diagnostics,
        {"kind": "command", "command": "pytest", "status": "failed", "rc": 1},
        {"kind": "summary", "exit": 1, "completion": "not_reached" if case == "not-completed" else "completed"},
    ]
    stdout = tmp_path / "stdout.bin"
    stdout.write_text("\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    record = tmp_path / "record.json"
    record.write_text(
        "{" if case == "unreadable" else json.dumps({"git_head": first, "stdout_path": str(stdout)}), encoding="utf-8"
    )
    monkeypatch.setenv(pyfltr_precommit._PREVIOUS_RECORD_ENV, str(record))
    monkeypatch.chdir(repo)
    launched = _record_pyfltr(monkeypatch, pytest_code=1 if case == "still-failing" else 0, whole=[])

    code = pyfltr_precommit.main(["--verification-manages-slot", "--integration", base])

    def targets(argv: list[str]) -> set[str]:
        return {str(pathlib.Path(path).relative_to(repo)) for path in argv if path.startswith(str(repo))}

    lint, tests = launched
    changed_tests = {"src/a_test.py", "src/b_test.py", *(() if case == "same-head" else ("src/c_test.py",))}
    assert targets(lint) >= changed_tests
    screen_test = "agent-toolkit/agent_toolkit/_atk/serve/screen_ui_test.py"
    if case == "screen":
        assert targets(tests) == {"src/b_test.py", "src/c_test.py", screen_test}
        return
    if case in {"narrowed", "still-failing"}:
        # 前回の失敗（b）とH1から変わった試験（c）だけを実行し、統合先から変わった試験（a）は除く。  pyfltr: allow-comment
        assert targets(tests) == {"src/b_test.py", "src/c_test.py"}
        # 絞った実行で前回の失敗が直っていなければ、統合時検証は失敗する。  pyfltr: allow-comment
        assert code == (1 if case == "still-failing" else 0)
        return
    assert code == 0
    assert targets(tests) == changed_tests


@pytest.mark.parametrize("changed", ["static", "other"])
def test_integration_runs_node_screen_tests_when_screen_scripts_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    """serveの画面のスクリプトが変わった統合だけ、Nodeの画面試験を変わった試験と同じく実行する。  pyfltr: allow-comment"""
    repo = _repository(tmp_path)
    static = repo / "agent-toolkit/agent_toolkit/_atk/serve/static"
    static.mkdir(parents=True)
    (static / "app.js").write_text("const x = 1;\n", encoding="utf-8")
    (static.parent / "screen_ui_test.py").write_text(
        "from support import _run_node_ui\n\n\ndef test():\n    _run_node_ui('x')\n", encoding="utf-8"
    )
    (static.parent / "plain_test.py").write_text("def test():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    target = static / "app.js" if changed == "static" else repo / "src" / "a.py"
    target.write_text("const x = 2;\n" if changed == "static" else "x = 2\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    launched = _record_pyfltr(monkeypatch)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0

    tests = [path for argv in launched[1:] for path in argv if path.endswith("_test.py")]
    expected = [str(static.parent / "screen_ui_test.py")] if changed == "static" else []
    assert tests == expected


@pytest.mark.parametrize(
    ("changed_rel", "expected_names"),
    [
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/shell.js",
            {"browser_shell_test.py", "browser_preload_test.py", "browser_layout_stability_test.py"},
        ),
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/sessions.js",
            {"browser_sessions_test.py", "browser_session_cost_test.py"},
        ),
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/app_wi_list.css",
            {"browser_wi_test.py"},
        ),
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/wi_push.js",
            {"browser_wi_test.py", "browser_web_push_test.py"},
        ),
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/common.js",
            {
                "browser_shell_test.py",
                "browser_preload_test.py",
                "browser_layout_stability_test.py",
                "browser_sessions_test.py",
                "browser_session_cost_test.py",
                "browser_wi_test.py",
                "browser_web_push_test.py",
            },
        ),
        ("src/a.py", set()),
    ],
)
def test_integration_selects_browser_tests_when_serve_static_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, changed_rel: str, expected_names: set[str]
) -> None:
    """serve/static/変更時は対応するbrowser試験が渡され、無関係な変更時は渡されない。  pyfltr: allow-comment"""
    repo = _repository(tmp_path)
    static = repo / "agent-toolkit/agent_toolkit/_atk/serve/static"
    static.mkdir(parents=True)
    for name in ("shell.js", "sessions.js", "app_wi_list.css", "wi_push.js", "common.js"):
        (static / name).write_text("/* v1 */\n", encoding="utf-8")
    all_browser = (
        "browser_shell_test.py",
        "browser_preload_test.py",
        "browser_layout_stability_test.py",
        "browser_sessions_test.py",
        "browser_session_cost_test.py",
        "browser_wi_test.py",
        "browser_web_push_test.py",
    )
    for name in all_browser:
        (static.parent / name).write_text("import pytest\n\n@pytest.mark.browser\ndef test_ok():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / changed_rel).write_text("/* v2 */\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    marked_calls: list[list[str]] = []
    monkeypatch.setattr(
        pyfltr_precommit,
        "_run_marked_tests",
        lambda root, executable, excluded, paths, *, label: marked_calls.append(list(paths)) or 0,
    )
    _record_pyfltr(monkeypatch)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0
    assert len(marked_calls) == 1
    actual_names = {pathlib.Path(path).name for path in marked_calls[0] if pathlib.Path(path).name.startswith("browser_")}
    assert actual_names == expected_names


def test_claude_plugin_validate_targets_include_hooks_dts_and_script_resolves_manifest(tmp_path: pathlib.Path) -> None:
    """hooks/*.d.tsがclaude-plugin-validateの対象に含まれ、validateスクリプトがplugin.jsonへ解決する。  pyfltr: allow-comment"""
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    config = pyfltr_precommit.load_config(config_dir=repo_root)
    plugin_validate = config.commands["claude-plugin-validate"]
    assert "agent-toolkit/hooks/*.d.ts" in plugin_validate.targets
    assert "claude-plugin-validate" not in config.values.get("fast-commands", [])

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


@pytest.mark.parametrize("build", ["_static_environment", "_integration_test_environment"])
def test_child_environments_drop_a_distribution_pythonpath(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, build: str
) -> None:
    """会話のシェルに残った配布物の`PYTHONPATH`で、検査とpytestが配布物の`agent_toolkit`を読まない。  pyfltr: allow-comment"""
    distribution = tmp_path / "plugin-input" / "agent-toolkit"
    (distribution / "agent_toolkit").mkdir(parents=True)
    (distribution / "agent_toolkit/__init__.py").write_text("", encoding="utf-8")
    worktree = tmp_path / "worktree"
    inside = worktree / "agent-toolkit"
    (inside / "agent_toolkit").mkdir(parents=True)
    (inside / "agent_toolkit/__init__.py").write_text("", encoding="utf-8")
    monkeypatch.chdir(worktree)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(distribution), str(tmp_path / "other"), str(inside)]))
    environment = getattr(pyfltr_precommit, build)()
    assert environment["PYTHONPATH"] == os.pathsep.join([str(tmp_path / "other"), str(inside)])


def test_repository_always_targets_include_invariants_result_kinds_and_hook_budgets() -> None:
    """入口やhookの実装だけが変わっても、結果区分と読込・出力の上限を統合前に検査する。  pyfltr: allow-comment"""
    root = pathlib.Path(__file__).resolve().parent.parent
    patterns = load_config(config_dir=root).values["pytest-always-targets"]
    toolkit = root / "agent-toolkit" / "agent_toolkit"
    selected = [pathlib.Path(path) for path in pyfltr_precommit._always_tests(root, patterns)]
    assert {path for path in selected if not path.name.endswith("_invariant_test.py")} == {
        toolkit / "atk_help_test.py",
        toolkit / "hook_budget_test.py",
        toolkit / "_hooks" / "output_budget_test.py",
    }
    tracked = [root / name for name in run_git(root, "ls-files", "*_test.py").stdout.split()]
    matched = filter_by_globs([path.relative_to(root) for path in tracked], patterns)
    assert sorted(root / path for path in matched) == sorted(selected)
