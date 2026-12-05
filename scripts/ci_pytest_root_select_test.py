import json
import os
import pathlib
import subprocess
import sys

import pytest
import yaml
from agent_toolkit._testing.git_repository import init_repository

pytest.importorskip("testscope")

_SCRIPT = pathlib.Path(__file__).with_name("ci_pytest_root_select.py")
_WORKFLOW = pathlib.Path(__file__).parents[1] / ".github" / "workflows" / "ci.yaml"
_FILES = {
    "scripts/ci_pytest_root_select.py": _SCRIPT.read_text(encoding="utf-8"),
    "cases.py": "CASES = [1]\n",
    "case_test.py": (
        "import pytest\n\nimport cases\n\n\n@pytest.mark.parametrize('n', cases.CASES)\ndef test_case(n):\n    assert n\n"
    ),
    "pytest.ini": "[pytest]\n",
    "calc.py": "def add(a, b):\n    return a + b\n",
    "text.py": "def shout(s):\n    return s.upper()\n",
    "calc_test.py": "import calc\n\n\ndef test_add():\n    assert calc.add(1, 2) == 3\n",
    "text_test.py": "import text\n\n\ndef test_shout():\n    assert text.shout('a') == 'A'\n",
    "README.md": "# sample\n",
}
_TARGETS = ["calc_test.py", "case_test.py", "text_test.py"]
_FAKE_UV = """#!/bin/sh
[ "$1" = sync ] && exit 0
shift
[ "$1" = --frozen ] && shift
case "$1" in
  python) shift; exec "$PYTHON_UNDER_TEST" "$@" ;;
  pytest) shift; exec "$PYTHON_UNDER_TEST" -m pytest -p no:cacheprovider "$@" ;;
esac
exit 99
"""


def _environ() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PYTEST_", "TESTSCOPE"))}
    return {**env, "PYTHONDONTWRITEBYTECODE": "1"}


@pytest.fixture(name="recorded")
def _recorded(tmp_path: pathlib.Path) -> pathlib.Path:
    root = init_repository(tmp_path / "repo", files=_FILES, commit_message="init")
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--testscope-record", *_TARGETS],
        cwd=root,
        env=_environ(),
        check=True,
        capture_output=True,
    )
    return root


def _forget_module_import(root: pathlib.Path, test_file: str) -> None:
    """試験ファイルのimportを試験へ帰属できなかった記録の形にする。  pyfltr: allow-comment"""
    path = root / ".testscope" / "map.json"
    mapping = json.loads(path.read_text(encoding="utf-8"))
    dropped = {index for index, dep in enumerate(mapping["deps"]) if dep == f"f:{test_file}::<module>"}
    assert dropped
    mapping["tests"] = {node: [i for i in ids if i not in dropped] for node, ids in mapping["tests"].items()}
    path.write_text(json.dumps(mapping), encoding="utf-8")


def _select(root: pathlib.Path, *targets: str) -> tuple[int, list[str], str]:
    completed = subprocess.run(
        [sys.executable, str(_SCRIPT), *targets],
        cwd=root,
        env=_environ(),
        check=False,
        capture_output=True,
        text=True,
    )
    return completed.returncode, [path for path in completed.stdout.split("\0") if path], completed.stderr


@pytest.mark.timeout(60)
def test_selects_only_tests_that_ran_the_changed_code(recorded: pathlib.Path) -> None:
    (recorded / "calc.py").write_text("def add(a, b):\n    return b + a\n", encoding="utf-8")
    (recorded / "README.md").write_text("# changed\n", encoding="utf-8")
    (recorded / "new_test.py").write_text("def test_new():\n    pass\n", encoding="utf-8")

    exit_code, selected, message = _select(recorded, *_TARGETS, "new_test.py")

    assert (exit_code, selected) == (0, ["calc_test.py", "new_test.py"]), message


@pytest.mark.timeout(60)
def test_new_test_in_recorded_file_is_selected(recorded: pathlib.Path) -> None:
    _forget_module_import(recorded, "text_test.py")
    with (recorded / "text_test.py").open("a", encoding="utf-8") as stream:
        stream.write("\n\ndef test_added():\n    assert False\n")

    exit_code, selected, message = _select(recorded, *_TARGETS)

    assert (exit_code, selected) == (0, ["text_test.py"]), message


@pytest.mark.timeout(60)
def test_new_parameter_in_unchanged_file_is_selected(recorded: pathlib.Path) -> None:
    (recorded / "cases.py").write_text("CASES = [1, 2]\n", encoding="utf-8")

    exit_code, selected, message = _select(recorded, *_TARGETS)

    assert exit_code == 0, message
    assert "case_test.py" in selected


def _run_ci_step(root: pathlib.Path, tmp_path: pathlib.Path) -> subprocess.CompletedProcess[str]:
    jobs = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    step = next(step for step in jobs["pytest-root"]["steps"] if step.get("name") == "Python 3.15 pytest 直下")
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    (bin_directory / "uv").write_text(_FAKE_UV, encoding="utf-8")
    (bin_directory / "uv").chmod(0o755)
    runner = tmp_path / "runner"
    runner.mkdir()
    env = {
        **_environ(),
        "PATH": f"{bin_directory}{os.pathsep}{os.environ['PATH']}",
        "PYTHON_UNDER_TEST": sys.executable,
        "RUNNER_TEMP": str(runner),
        "GITHUB_OUTPUT": str(runner / "output"),
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/feature",
        "TEST_SHARD": "1/1",
    }
    return subprocess.run(["bash", "-c", step["run"]], cwd=root, env=env, check=False, capture_output=True, text=True)


@pytest.mark.timeout(120)
@pytest.mark.parametrize("failing", [True, False])
def test_ci_step_fails_when_a_test_added_to_a_recorded_file_fails(
    recorded: pathlib.Path, tmp_path: pathlib.Path, failing: bool
) -> None:
    """CIの直下pytestのstepが、既存の試験ファイルへ足した試験を実行し、その失敗を返す。  pyfltr: allow-comment"""
    _forget_module_import(recorded, "text_test.py")
    with (recorded / "text_test.py").open("a", encoding="utf-8") as stream:
        stream.write(f"\n\ndef test_added():\n    assert {not failing}\n")

    completed = _run_ci_step(recorded, tmp_path)

    assert (completed.returncode != 0) is failing, completed.stdout
    assert "text_test.py::test_added" in completed.stdout


@pytest.mark.timeout(60)
def test_documentation_change_selects_nothing(recorded: pathlib.Path) -> None:
    (recorded / "README.md").write_text("# changed\n", encoding="utf-8")

    assert _select(recorded, *_TARGETS)[:2] == (0, [])


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("relative", "content"),
    [
        ("conftest.py", "import pytest\n"),
        ("pytest.ini", "[pytest]\naddopts = -q\n"),
        ("settings.toml", "key = 1\n"),
    ],
)
def test_change_that_cannot_be_scoped_requests_a_full_run(recorded: pathlib.Path, relative: str, content: str) -> None:
    (recorded / relative).write_text(content, encoding="utf-8")

    exit_code, selected, message = _select(recorded, *_TARGETS)

    assert (exit_code, selected) == (3, []), message
    assert "全件を実行する" in message


@pytest.mark.timeout(60)
def test_missing_record_requests_a_full_run(tmp_path: pathlib.Path) -> None:
    root = init_repository(tmp_path / "repo", files=_FILES, commit_message="init")

    assert _select(root, *_TARGETS)[:2] == (3, [])
