import pathlib
import subprocess
import sys

import check_comments
import pytest
from agent_toolkit._testing.git_repository import init_repository, run_git

MARK = "pyfltr: allow-comment"


def _repository(tmp_path: pathlib.Path, files: dict[str, str]) -> pathlib.Path:
    return init_repository(
        tmp_path / "repo",
        files={
            "other.py": "def linked_name():\n    return 1\n",
            "docs/design.md": "x\n",
            "plugin/skills/some/SKILL.md": "x\n",
            **files,
        },
        commit_message="基点",
    )


def _messages(tmp_path: pathlib.Path, name: str, source: str) -> list[str]:
    repo = _repository(tmp_path, {name: source})
    return [message for _, message in check_comments.diagnose(name, source, check_comments.Links(repo))]


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.py", "# 値を足す。\nx = 1\n"),
        ("a.py", f"# 値を足す。  {MARK}\nx = 1\n"),
        ("a.py", f"# 値を足す。  {MARK}(説明)\nx = 1\n"),
        ("a.py", f"# 値を足す。  {MARK}()\nx = 1\n"),
        ("a.py", f"# 値を足す。  {MARK}(外部制約) {MARK}\nx = 1\n"),
        ("a.py", f'def f():\n    """値を返す。 {MARK}"""\n    return 1\n'),
        ("a.js", f"// 値を足す。 {MARK}\nlet x = 1;\n"),
        ("a.css", f"/* 余白 {MARK} */\na {{ margin: 0 }}\n"),
        ("a.sh", f"# 値を足す。 {MARK}\nx=1\n"),
    ],
)
def test_explanations_without_a_known_kind_must_be_removed(tmp_path: pathlib.Path, name: str, source: str) -> None:
    assert _messages(tmp_path, name, source) == [check_comments.REMOVE]


@pytest.mark.parametrize("kind", ["外部制約", "実行時に参照", "公開API", "判断の理由"])
def test_known_kinds_pass(tmp_path: pathlib.Path, kind: str) -> None:
    source = f'def f():\n    """npmは未知のキーを警告する。 {MARK}({kind})"""\n    return 1  # 補足。 {MARK}（{kind}）\n'
    assert not _messages(tmp_path, "a.py", source)


@pytest.mark.parametrize(
    ("target", "accepted"),
    [
        ("`docs/design.md`", True),
        ("`design.md`", True),
        ("`docs`", True),
        ("`plugin:some/SKILL.md`", True),
        ("`plugin:other/SKILL.md`", False),
        ("`linked_name()`", True),
        ("`other.linked_name`", True),
        ("`local_name`", True),
        ("`docs/missing.md`", False),
        ("`missing_name`", False),
        ("`a.py`", False),
        ("linked_name", False),
    ],
)
def test_link_requires_an_existing_path_or_name(tmp_path: pathlib.Path, target: str, accepted: bool) -> None:
    source = f"# {target}と一緒に直す。 {MARK}(連動先)\nlocal_name = 1\n"
    assert _messages(tmp_path, "a.py", source) == ([] if accepted else [check_comments.MISSING_LINK])


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        ("再起動では警告しない（20261227-113254-269.md）。", True),
        ("再起動では警告しない。", False),
        ("再起動では警告しない（2026-12-27の発話）。", False),
        ("再起動では警告しない（120261227-113254-269.md）。", False),
    ],
)
def test_user_decision_requires_a_wi_name(tmp_path: pathlib.Path, body: str, accepted: bool) -> None:
    source = f"# {body} {MARK}(ユーザーの決定)\nx = 1\n"
    assert _messages(tmp_path, "a.py", source) == ([] if accepted else [check_comments.MISSING_WI])


@pytest.mark.parametrize(
    "definition",
    [
        "def test_x():",
        "async def test_x():",
        "class T:\n  def test_x(self):",
        "if x:\n  pass\nelse:\n  def test_x():",
        "with x:\n  def test_x():",
        "try:\n  pass\nexcept E:\n  def test_x():",
        "match x:\n case 1:\n  def test_x():",
        "def outer():\n  def test_x():",
    ],
)
def test_docstring_of_a_test_never_passes(tmp_path: pathlib.Path, definition: str) -> None:
    source = f'{definition}\n    """npmの制約。 {MARK}(外部制約)"""\n    assert True\n'
    assert _messages(tmp_path, "a_test.py", source) == [check_comments.TEST_DOCSTRING]


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.py", "#!/usr/bin/env python\n# -*- coding: utf-8 -*-\nimport os  # noqa: F401\n"),
        ("a.py", "# PYTHON_ARGCOMPLETE_OK\n# agent-doc-tone: test-data\n# MIT License\n#\n# Copyright (c) 2026 a\nx = 1\n"),
        ("a.py", "# /// script\n# dependencies = []\n# ///\nx = 1  # type: ignore[assignment]\n"),
        ("a.py", f'x = "# {MARK}"\n'),
        ("a.sh", "#!/bin/bash\n# shellcheck disable=SC2034\nx=1\n"),
        ("a.rs", "// SAFETY: 長さを確かめた。\nfn f() {}\n"),
        ("a.ts", "// SPDX-License-Identifier: MIT\nexport const x = 1;\n"),
    ],
)
def test_tool_directives_and_strings_pass(tmp_path: pathlib.Path, name: str, source: str) -> None:
    assert not _messages(tmp_path, name, source)


def test_module_docstring_passes_only_when_the_file_reads_it(tmp_path: pathlib.Path) -> None:
    source = '"""値を足す。"""\n\nprint(DESCRIPTION)\n'
    assert not _messages(tmp_path / "shown", "a.py", source.replace("DESCRIPTION", "__doc__"))
    assert _messages(tmp_path / "hidden", "a.py", source) == [check_comments.REMOVE]


def test_one_kind_covers_adjacent_whole_line_comments_only(tmp_path: pathlib.Path) -> None:
    block = f"# npmは未知のキーを警告する。\n# そのため渡さない。 {MARK}(外部制約)\n"
    assert not _messages(tmp_path / "block", "a.py", f"{block}x = 1\n")
    assert _messages(tmp_path / "apart", "a.py", f"# 値を足す。\nx = 1\n{block}") == [check_comments.REMOVE]
    assert _messages(tmp_path / "trailing", "a.py", f"x = 1  # 値を足す。\n{block}") == [check_comments.REMOVE]


def test_link_check_works_with_recursive_submodules(tmp_path: pathlib.Path) -> None:
    source = f"# `linked_name`と一緒に直す。 {MARK}(連動先)\nx = 1\n"
    repo = _repository(tmp_path, {"a.py": source})
    run_git(repo, "config", "submodule.recurse", "true")
    assert not check_comments.diagnose("a.py", source, check_comments.Links(repo))


def test_second_failure_in_a_file_points_to_the_first_message(tmp_path: pathlib.Path) -> None:
    assert _messages(tmp_path, "a.py", "# 一つ目。\nx = 1\n# 二つ目。\n") == [
        check_comments.REMOVE,
        check_comments.REMOVE_AGAIN,
    ]


def test_command_reports_position_and_passes_after_removal(tmp_path: pathlib.Path) -> None:
    repo = _repository(tmp_path, {"a.py": f"x = 1\n\n# 値を足す。 {MARK}\ny = 2\n"})

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(pathlib.Path(check_comments.__file__)), "--", "a.py", "docs/design.md"],
            cwd=repo,
            check=False,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )

    failed = run()
    assert (failed.returncode, failed.stdout.partition(" ")[0]) == (1, "a.py:3:1:"), failed.stderr
    (repo / "a.py").write_text("x = 1\n\ny = 2\n", encoding="utf-8")
    assert run().returncode == 0
