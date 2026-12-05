import os
import pathlib
import subprocess
import sys

import pytest
from agent_toolkit._testing.git_repository import init_repository

pytest.importorskip("testscope")

_SCRIPT = pathlib.Path(__file__).with_name("ci_pytest_root_select.py")
_FILES = {
    "pytest.ini": "[pytest]\n",
    "calc.py": "def add(a, b):\n    return a + b\n",
    "text.py": "def shout(s):\n    return s.upper()\n",
    "calc_test.py": "import calc\n\n\ndef test_add():\n    assert calc.add(1, 2) == 3\n",
    "text_test.py": "import text\n\n\ndef test_shout():\n    assert text.shout('a') == 'A'\n",
    "README.md": "# sample\n",
}
_TARGETS = ["calc_test.py", "text_test.py"]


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
