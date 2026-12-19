import json
import pathlib
import re
from collections.abc import Callable
from typing import NamedTuple

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import constants, entries
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY

_REPO = "github.com/example/repo"


class _Result(NamedTuple):
    stdout: str
    stderr: str


@pytest.fixture(name="run")
def _run_fixture(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Callable[..., _Result]:
    def run(notes: pathlib.Path, *arguments: str, expected: int = 0) -> _Result:
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
        monkeypatch.chdir(notes.parent)
        capsys.readouterr()
        with pytest.raises(SystemExit) as exit_info:
            atk.main(["wi", *arguments])
        captured = capsys.readouterr()
        assert exit_info.value.code == expected, captured.out + captured.err
        return _Result(captured.out, captured.err)

    return run


def test_public_transitions_keep_one_dated_file(tmp_path: pathlib.Path, run: Callable[..., _Result]) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="初期状態")
    body = tmp_path / "body.md"
    body.write_text(AGENT_AWI_BODY, encoding="utf-8")
    run(notes, "add", "--source=agent", f"--target-repo={_REPO}", "--body-file", str(body))
    paths = list(entries.iter_entry_paths(notes))
    assert len(paths) == 1
    path = paths[0]
    filename = path.name
    assert path == notes / filename[:4] / filename[4:6] / filename
    for action, state, flags in (
        ("start-processing", "processing", []),
        ("hold", "hold", ["--state=processing"]),
        ("unhold", "inbox", []),
        ("adopt", "adopted", ["--note=採用"]),
        ("return-to-inbox", "inbox", ["--state=adopted"]),
        ("reject", "rejected", ["--note=不採用"]),
        ("return-to-inbox", "inbox", ["--state=rejected"]),
    ):
        run(notes, action, filename, *flags, f"--target-repo={_REPO}")
        assert list(entries.iter_entry_paths(notes)) == [path]
        assert entries.entry_state_of(path) == state
        assert not any((notes / previous).exists() for previous in constants.WI_STATES)


def _selected(notes: pathlib.Path, state: str) -> set[str]:
    return {
        record[0].name
        for record in entries.select_entries(
            notes, status=state, target_repo=_REPO, entry_type="all", answered="all", source=None
        )
    }


def test_saved_draft_with_section_defect_remains_processable_and_rejects_unfilled_placeholder(tmp_path, run):
    name = "20261020-120000-001.md"
    relative = f"2026/10/{name}"
    original = f"---\ntype: awi\nstate: inbox\nsource: agent\ntarget_repo: {_REPO}\n---\n\n# 既存の依頼\n\n古い本文\n"
    notes = git_repository.init_repository(tmp_path / "notes", files={relative: original}, commit_message="既存項目")
    listed = run(notes, "list", "--state=all", "--jsonl", "--skip-pull", f"--target-repo={_REPO}")
    assert [json.loads(line)["filename"] for line in listed.stdout.splitlines()] == [name]
    assert "古い本文" in run(notes, "show", name, "--skip-pull").stdout
    assert _selected(notes, "processable") == {name}
    run(notes, "start-processing", name, f"--target-repo={_REPO}")
    assert entries.entry_state_of(notes / relative) == "processing"
    body = tmp_path / "updated.md"
    body.write_text("本文だけの置き換え", encoding="utf-8")
    run(notes, "edit", name, "--body-file", str(body))
    assert "本文だけの置き換え" in (notes / relative).read_text(encoding="utf-8")
    before = (notes / relative).read_bytes()
    invalid = tmp_path / "invalid.md"
    invalid.write_text("{{未置換}}を残した本文", encoding="utf-8")
    refused = run(notes, "edit", name, "--body-file", str(invalid), expected=1)
    assert "未置換のプレースホルダー" in refused.stderr and name in refused.stderr
    assert (notes / relative).read_bytes() == before


def test_public_startup_migrates_all_states_and_keeps_history_and_selection(
    tmp_path: pathlib.Path, run: Callable[..., _Result]
) -> None:
    names = {state: f"20261020-120000-{number:03d}.md" for number, state in enumerate(constants.WI_STATES, 1)}
    files = {
        f"{state}/{name}": f"---\ntype: awi\ntarget_repo: {_REPO}\n---\n\n# 移行対象\n" + "保存する本文\n" * 20
        for state, name in names.items()
    }
    old_question = "20261020-120000-006.md"
    old_feedback = "20261020-120000-007.md"
    files[f"tbd/inbox/{old_question}"] = f"---\ntarget_repo: {_REPO}\n---\n\n## 質問\n\n移行対象\n\n## 回答\n\n"
    files[f"feedback/hold/{old_feedback}"] = f"---\ntarget_repo: {_REPO}\n---\n\n# 移行対象\n" + "保存する本文\n" * 20
    notes = git_repository.init_repository(tmp_path / "notes", files=files, commit_message="旧配置の全状態")
    original_head = git_repository.git_output(notes, "rev-parse", "HEAD")

    before = {state: _selected(notes, state) for state in constants.WI_STATES}
    run(notes, "list", "--state=all", "--jsonl", "--skip-pull", f"--target-repo={_REPO}")
    assert git_repository.git_output(notes, "rev-list", "--count", "HEAD") == "2"
    assert not any((notes / state).exists() for state in (*constants.WI_STATES, "tbd", "feedback"))
    for state, name in [*names.items(), ("inbox", old_question), ("hold", old_feedback)]:
        path = notes / "2026" / "10" / name
        assert entries.entry_state_of(path) == state
        history = git_repository.git_output(notes, "log", "--follow", "--format=%H", "--", str(path.relative_to(notes)))
        assert original_head in history.splitlines()
    for state in constants.WI_STATES:
        expected = before[state] | {"inbox": {old_question}, "hold": {old_feedback}}.get(state, set())
        assert _selected(notes, state) == expected
    everything = set(names.values()) | {old_question, old_feedback}
    common = ["--state=all", "--skip-pull", f"--target-repo={_REPO}"]
    listed = run(notes, "list", "--jsonl", *common)
    assert {json.loads(line)["filename"] for line in listed.stdout.splitlines()} == everything
    shown = run(notes, "show", "--all", "--summary-only", *common)
    assert set(re.findall(r"^### (\S+\.md) \[", shown.stdout, re.MULTILINE)) == everything
    found = run(notes, "grep", "-l", "-F", "移行対象", *common)
    assert set(found.stdout.splitlines()) == everything
    late = notes / "inbox" / "20261020-120000-008.md"
    late.parent.mkdir()
    late.write_text(f"---\ntype: awi\ntarget_repo: {_REPO}\n---\n\n# 旧版の遅着\n", encoding="utf-8")
    run(notes, "list", "--state=all", "--jsonl", "--skip-pull", f"--target-repo={_REPO}")
    assert not late.exists()
    assert (notes / "2026" / "10" / late.name).exists()


@pytest.mark.parametrize("problem", ["collision", "frontmatter"])
def test_public_migration_reports_every_problem_without_partial_changes(
    tmp_path: pathlib.Path, problem: str, run: Callable[..., _Result]
) -> None:
    names = [f"20261020-120000-{number:03d}.md" for number in range(1, 4)]
    content = f"---\ntype: awi\ntarget_repo: {_REPO}\n---\n\n# 要求\n"
    files = {f"inbox/{name}": content for name in names}
    for name in names[1:]:
        if problem == "collision":
            files[f"2026/10/{name}"] = content.replace("type: awi", "type: awi\nstate: hold")
        else:
            files[f"inbox/{name}"] = "---\ninvalid: [\n---\n\n破損\n"
    notes = git_repository.init_repository(tmp_path / "notes", files=files, commit_message="問題を含む旧配置")
    before = {path.relative_to(notes): path.read_bytes() for path in notes.rglob("*.md")}
    head = git_repository.git_output(notes, "rev-parse", "HEAD")
    result = run(notes, "list", "--state=all", "--skip-pull", f"--target-repo={_REPO}", expected=2)
    assert all(name in result.stderr for name in names[1:])
    assert {path.relative_to(notes): path.read_bytes() for path in notes.rglob("*.md")} == before
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == head
