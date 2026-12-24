import pathlib
import subprocess
import sys
from typing import Any

import check_file_lines
import pytest
from agent_toolkit._testing.git_repository import git_output, init_repository, run_git


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        ("file.py", b"x\n" * 1000, 0),
        ("file.py", b"x\n" * 1001, 1),
        ("file.py", b"x\r\n" * 1001, 1),
        ("file.py", b"\0" + b"x\n" * 1001, 0),
        ("日本語 空白.py", b"x\n" * 1001, 1),
        ("notes.md", b"x\n" * 5000, 0),
        ("plugin/skills/sample/SKILL.md", b"x\n" * 5000, 0),
        ("plugin/skills/sample/references/detail.md", b"x\n" * 5000, 0),
    ],
)
def test_code_lines_and_markdown_exemptions(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], name: str, content: bytes, expected: int
) -> None:
    repository = init_repository(tmp_path)
    target = repository / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    run_git(repository, "add", "--", name)

    assert check_file_lines.check_repository(repository) == expected
    output = capsys.readouterr()
    assert output.err == (f"{check_file_lines.Check.MISTAKE}\n" if expected else "")
    assert output.out.startswith(f"{name}:1: error: ") == bool(expected)


def test_selected_files_check_only_requested_paths_unless_policy_changes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository = init_repository(
        tmp_path,
        files={
            "big.py": "x\n" * 1001,
            "small.py": "x\n" * 10,
            "pyproject.toml": "[project]\nname = 'x'\n",
        },
    )
    run_git(repository, "add", ".")

    assert check_file_lines.check_repository(repository, [repository / "small.py"]) == 0
    assert check_file_lines.check_repository(repository, [repository / "big.py"]) == 1
    assert check_file_lines.check_repository(repository, [repository / "pyproject.toml"]) == 1
    capsys.readouterr()


@pytest.mark.parametrize(
    ("attribute", "expected"),
    [("linguist-generated", 0), ("linguist-vendored", 0), ("-linguist-generated", 1), ("linguist-generated=false", 1)],
)
def test_attributes(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], attribute: str, expected: int) -> None:
    repository = init_repository(
        tmp_path, files={".gitattributes": f"generated.py {attribute}\n", "generated.py": "x\n" * 1001}
    )
    run_git(repository, "add", ".")
    assert check_file_lines.check_repository(repository) == expected
    assert capsys.readouterr().out.startswith("generated.py:1:") == bool(expected)


@pytest.mark.parametrize("query", ["rev-parse", "ls-files", "check-attr"])
def test_git_query_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], query: str
) -> None:
    repository = init_repository(tmp_path)
    original = subprocess.run

    def fail_query(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if query in command:
            return subprocess.CompletedProcess(command, 128, b"", b"query failed")
        return original(command, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_query)
    assert check_file_lines.check_repository(repository) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "query failed" in output.err
    assert "次の操作:" in output.err


def test_cli_from_subdirectory(tmp_path: pathlib.Path) -> None:
    repository = init_repository(tmp_path, files={"root.py": "x\n" * 1001})
    run_git(repository, "add", ".")
    directory = repository / "nested"
    directory.mkdir()
    result = subprocess.run(
        [sys.executable, str(pathlib.Path(check_file_lines.__file__).resolve())],
        cwd=directory,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert result.returncode == 1
    assert result.stdout.startswith("root.py:1: error: 1001行が上限1000行")
    assert result.stderr == f"{check_file_lines.Check.MISTAKE}\n"


def test_main_outside_git(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(pathlib.Path, "cwd", lambda: tmp_path)
    assert check_file_lines.main([]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "次の操作:" in output.err


@pytest.mark.parametrize("case", ["unrelated", "code-worsened", "unknown-base"])
def test_integration_only_exempts_unchanged_overages(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    repository = init_repository(tmp_path, files={"known.py": "x\n" * 1001})
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", "取り込み前")
    base = git_output(repository, "rev-parse", "HEAD")
    if case == "code-worsened":
        (repository / "known.py").write_bytes(b"x\n" * 1002)
    else:
        (repository / "unrelated.md").write_bytes(b"x\n")
    run_git(repository, "add", "-A")
    if case == "unknown-base":
        base = "a" * len(base)
    expected = {"unrelated": 0, "unknown-base": 2}.get(case, 1)
    assert check_file_lines.check_repository(repository, integration_base=base) == expected
    output = capsys.readouterr().out
    if case == "unrelated":
        assert "known.py: 取り込み前から変わらない行数上限超過" in output
    elif case == "code-worsened":
        assert "known.py:1: error: 1002行" in output
