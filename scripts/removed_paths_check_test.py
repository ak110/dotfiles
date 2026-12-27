import pathlib

import removed_names_check
import removed_paths_check
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git


def _merge_two_lanes(
    tmp_path: pathlib.Path, base: dict[str, str], first: dict[str, str | None], second: dict[str, str | None]
) -> tuple[pathlib.Path, str]:
    repo = init_repository(tmp_path / "repo", initial_branch="main")
    for relative, text in base.items():
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text(text, encoding="utf-8")
    target = commit_all(repo, "統合先")
    for branch, changes in (("first", first), ("second", second)):
        run_git(repo, "checkout", "-q", "-b", branch, target)
        for relative, text in changes.items():
            if text is None:
                (repo / relative).unlink()
            else:
                (repo / relative).parent.mkdir(parents=True, exist_ok=True)
                (repo / relative).write_text(text, encoding="utf-8")
        commit_all(repo, branch)
    run_git(repo, "merge", "-q", "--no-edit", "first")
    return repo, git_output(repo, "rev-parse", target)


def test_merged_reference_to_a_file_removed_by_the_other_lane_is_found(tmp_path: pathlib.Path) -> None:
    base = {"skills/review/references/verdicts.md": "判定\n", "skills/review/references/record.md": "記録\n"}
    repo, target = _merge_two_lanes(
        tmp_path,
        base,
        {"skills/review/references/verdicts.md": None, "skills/review/references/record.md": "記録\n判定\n"},
        {"tests/verdict_test.py": 'PATH = "skills/review/references/verdicts.md"\n'},
    )
    assert removed_paths_check.references(repo, target) == {"skills/review/references/verdicts.md": ["tests/verdict_test.py:1"]}


def test_renamed_file_with_a_prefix_is_not_a_reference_to_the_old_name(tmp_path: pathlib.Path) -> None:
    repo, target = _merge_two_lanes(
        tmp_path,
        {"pkg/queue.py": "x = 1\n"},
        {"pkg/queue.py": None, "pkg/lane_queue.py": "x = 1\n"},
        {"note.md": "`pkg/lane_queue.py`を読む\n", "stale.md": "旧いqueue.pyを読む\n"},
    )
    assert removed_paths_check.references(repo, target) == {"pkg/queue.py": ["stale.md:1"]}


def test_filename_suffixes_are_distinct_from_punctuation(tmp_path: pathlib.Path) -> None:
    repo, target = _merge_two_lanes(
        tmp_path,
        {"bin/run": "", "conf/rules.md": ""},
        {"bin/run": None, "bin/run/tool.py": "", "conf/rules.md": None, "conf/rules.md.tmpl": ""},
        {
            "app.py": "runtime = 'bin/run-fast'\n",
            "README.md": "bin/run/tool.py\nrun/tool.py\n",
            "doc.txt": "conf/rules.md.tmpl\nbin/run:12\n「rules.md」\nSee conf/rules.md.\n",
        },
    )
    assert removed_paths_check.references(repo, target) == {
        "bin/run": ["doc.txt:2"],
        "conf/rules.md": ["doc.txt:3", "doc.txt:4"],
    }


def test_merge_without_references_passes_and_history_docs_are_ignored(tmp_path: pathlib.Path) -> None:
    base = {"skills/old.md": "旧\n", "skills/keep.md": "残す\n"}
    repo, target = _merge_two_lanes(
        tmp_path,
        base,
        {"skills/old.md": None, "docs/development/history.md": "skills/old.mdを消した\n"},
        {"skills/keep.md": "残す\n追記\n"},
    )
    assert removed_paths_check.references(repo, target) == {}


def test_merged_reference_to_a_function_moved_by_the_other_lane_is_found(tmp_path: pathlib.Path) -> None:
    base = {"pkg/__init__.py": "", "pkg/runner.py": "def is_running():\n    return True\n"}
    repo, target = _merge_two_lanes(
        tmp_path,
        base,
        {"pkg/runner.py": "", "pkg/state_file.py": "def is_running():\n    return True\n"},
        {"pkg/user.py": "from pkg import runner\n\n\ndef run():\n    return runner.is_running()\n"},
    )
    report = removed_names_check.check(repo, target)
    assert {removed.label for removed in report.blocking} == {"pkg.runner.is_running"}


def test_reference_to_a_removed_non_ascii_path_is_found_with_quoted_paths(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path / "repo", initial_branch="main")
    run_git(repo, "config", "core.quotePath", "true")
    (repo / "旧ファイル.txt").write_text("旧\n", encoding="utf-8")
    base = commit_all(repo, "基点")
    (repo / "旧ファイル.txt").unlink()
    (repo / "案内.md").write_text("旧ファイル.txtを読む\n", encoding="utf-8")
    commit_all(repo, "削除")
    assert removed_paths_check.references(repo, base) == {"旧ファイル.txt": ["案内.md:1"]}
