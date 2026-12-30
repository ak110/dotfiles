import pathlib
import subprocess
import typing

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter, provisional
from agent_toolkit._common import process_tree
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.atk_support import _make_subprocess_fake, _setup_notes, _write_awi_file

_REPO = "github.com/example/foo"
_POLICY = """### 先行適用

- 対象: target_repo
- 根拠: 誤報を防ぐ
- 指示: 集計日を書く
- 解除: 3.0.0
"""
_VALID = f"# 要求\n\n## 反映内容と反映先\n\n変更する。\n\n{_POLICY}"
_SPOKEN = _VALID.replace("誤報を防ぐ", "ユーザーの発話: 日付が分からない").replace("対象: target_repo", "対象: agent-toolkit")
_PLAIN = "# 要求\n\n## 反映内容と反映先\n\n変更する。\n"
_APPENDED = f"{_PLAIN}\n## 追記: 指示\n\n{_POLICY}"
_INCOMPLETE = _APPENDED.replace("- 解除: 3.0.0\n", "")


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    return notes


def _run(tmp_path: pathlib.Path, draft: str, *args: str) -> int:
    path = tmp_path / "draft.md"
    path.write_text(draft, encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", *args, "--body-file", str(path)], home=tmp_path)
    assert isinstance(result.value.code, int)
    return result.value.code


@pytest.mark.parametrize("dry_run", [(), ("--dry-run",)], ids=["save", "dry-run"])
@pytest.mark.parametrize(
    ("body", "code"),
    [
        (_VALID, 0),
        (_APPENDED, 0),
        (f"{_VALID}\n続きの説明。\n", 0),
        (_INCOMPLETE, 1),
        (_VALID.replace("- 根拠", "- 理由"), 1),
        (f"{_VALID}\n## 追記: 指示\n\n{_POLICY}", 1),
        (f"{_PLAIN}\n```markdown\n{_POLICY}```\n", 0),
        (_PLAIN + "\n" + "".join(f"> {line}\n" for line in _POLICY.splitlines()), 0),
        (f"{_PLAIN}\n## ユーザー発言の逐語引用\n\n> ### 先行適用\n", 0),
    ],
    ids=["valid", "appendix", "followed", "incomplete", "label", "second", "code", "quote", "quotation-section"],
)
@pytest.mark.usefixtures("notes")
def test_add_rejects_undelivered_policy(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str, code: int, dry_run: tuple[str, ...]
) -> None:
    assert _run(tmp_path, body, "add", "--type=awi", f"--target-repo={_REPO}", "--source=process-wi", *dry_run) == code
    output = capsys.readouterr()
    assert ("- 解除: <1行>" in output.out + output.err) == bool(code)


@pytest.mark.parametrize("parent", ["ユーザー発言の逐語引用", "ユーザーコメント"])
@pytest.mark.parametrize("dry_run", [(), ("--dry-run",)], ids=["save", "dry-run"])
def test_misplaced_policy(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], parent: str, dry_run: tuple[str, ...]
) -> None:
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_VALID, source="process-wi")
    before = path.read_bytes()
    misplaced = f"## {parent}\n\n{_POLICY}"
    for draft, args in [
        (f"{_PLAIN}\n{misplaced}", ("add", "--type=awi", f"--target-repo={_REPO}", "--source=process-wi")),
        (f"{_PLAIN}\n{misplaced}", ("edit", "entry.md")),
        (misplaced, ("edit", "entry.md", "--append")),
    ]:
        assert _run(tmp_path, draft, *args, *dry_run) == 1
        output = capsys.readouterr()
        for heading in ("## ユーザー発言の逐語引用", "## ユーザーコメント", "### 先行適用"):
            assert heading in output.out + output.err
    assert path.read_bytes() == before


def test_edit_preserves_a_comment_with_a_policy_heading(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    comment = f"## ユーザーコメント\n\n{_POLICY}"
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=f"{_INCOMPLETE}\n{comment}", source="process-wi")
    assert _run(tmp_path, _VALID, "edit", "entry.md") == 0
    assert path.read_text(encoding="utf-8").rstrip().endswith(comment.rstrip())


def test_edit_and_append_reject_undelivered_policy(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_PLAIN, source="process-wi")
    before = path.read_bytes()
    incomplete = _INCOMPLETE.removeprefix(_PLAIN)
    assert _run(tmp_path, incomplete, "edit", "entry.md", "--append") == 1
    assert _run(tmp_path, _INCOMPLETE, "edit", "entry.md") == 1
    assert path.read_bytes() == before
    assert _run(tmp_path, _VALID, "edit", "entry.md") == 0
    assert _run(tmp_path, f"## 追記: 指示\n\n{_POLICY}", "edit", "entry.md", "--append") == 1
    assert _run(tmp_path, "## 処理結果\n\n確かめた。\n", "edit", "entry.md", "--append") == 0


def test_edit_of_misplaced_policy_checks_new_fields_and_continuations(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    draft = _INCOMPLETE.replace("追記: 指示", "ユーザー発言の逐語引用")
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=draft, source="process-wi")
    before = path.read_bytes()
    for extra in ("- 解除: 3.0.0", "  ほかの集計にも適用する"):
        for flags in ((), ("--dry-run",)):
            assert _run(tmp_path, draft + extra, "edit", "entry.md", *flags) == 1
    assert path.read_bytes() == before
    assert _run(tmp_path, "別の記録。", "edit", "entry.md", "--append") == 0
    assert _run(tmp_path, _VALID, "edit", "entry.md") == 0


def test_saved_incomplete_policy_does_not_block_other_changes(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_INCOMPLETE, source="process-wi")
    assert _run(tmp_path, "続きの記録。\n", "edit", "entry.md", "--append") == 0
    assert _run(tmp_path, "続きの記録。\n", "edit", "entry.md", "--append") == 0
    assert path.read_text(encoding="utf-8").count("続きの記録。") == 2
    assert _run(tmp_path, _INCOMPLETE.replace("変更する", "直す"), "edit", "entry.md") == 0
    assert _run(tmp_path, _INCOMPLETE.replace("集計日", "集計時刻"), "edit", "entry.md") == 1


def test_only_a_new_text_written_by_the_user_is_saved_with_an_incomplete_policy() -> None:
    human = {"source": "human"}
    commented = f"{_PLAIN}\n## ユーザーコメント\n\n{_INCOMPLETE.removeprefix(_PLAIN).replace('## 追記: 指示', '')}"
    agent = {"source": "process-wi"}
    assert not provisional.undeliverable(human, _INCOMPLETE)
    assert provisional.undeliverable(human, _INCOMPLETE, (human, _PLAIN)), "担当が書き足した節は、配れる形を求める"
    assert not provisional.undeliverable(human, _INCOMPLETE, (human, _INCOMPLETE))
    assert provisional.undeliverable(agent, commented, (agent, _PLAIN))
    assert not provisional.undeliverable(agent, commented.replace("変更する", "直す"), (agent, commented))


@pytest.mark.parametrize(
    ("source", "body", "from_user"),
    [
        (None, _SPOKEN, True),
        ("human", _SPOKEN, True),
        ("intervene", _SPOKEN, True),
        ("process-wi", _SPOKEN, False),
        ("process-wi", f"{_SPOKEN}\n## ユーザーコメント\n\n続けて。\n", True),
        ("process-wi", f"{_SPOKEN}\n## ユーザー発言の逐語引用\n\n> 続けて\n", True),
        ("human", _SPOKEN.replace("ユーザーの発話", "担当の判断"), False),
        ("human", _SPOKEN.replace("対象: agent-toolkit", "対象: target_repo"), False),
    ],
    ids=["screen", "human", "intervene", "agent", "comment", "quotation", "agent-basis", "repository"],
)
def test_instructions_of_the_user_are_told_from_policies_of_agents(
    tmp_path: pathlib.Path, source: str | None, body: str, from_user: bool
) -> None:
    metadata = {"target_repo": _REPO, "type": "awi", "state": "inbox"} | ({"source": source} if source else {})
    path = "2026/12/20261223-000000-001.md"
    notes = git_repository.init_repository(
        tmp_path / "notes", files={path: frontmatter.serialize_frontmatter(metadata, "\n" + body)}, commit_message="投入"
    )
    assert list(provisional.user_instructions(notes)) == ([path] if from_user else [])


@pytest.mark.parametrize(
    "body",
    [
        _VALID,
        _APPENDED,
        f"{_VALID}\n続きの説明。\n",
        _VALID.replace("### 先行適用", "###  先行適用"),
        f"{_PLAIN}\n### 先行適用\n- 解除: 3.0.0\n* **指示**: 集計日を\n  書く\n根拠：誤報を防ぐ\n- 対象: `agent-toolkit`\n",
    ],
    ids=["last-in-first-section", "appendix", "followed", "two-spaces", "free-order"],
)
def test_policy_is_delivered_wherever_it_is_written(tmp_path: pathlib.Path, body: str) -> None:
    metadata = {"target_repo": _REPO, "type": "awi", "state": "processing", "source": "process-wi"}
    notes = git_repository.init_repository(
        tmp_path / "notes",
        files={
            "2026/12/20261223-000000-001.md": frontmatter.serialize_frontmatter(
                metadata, "\n" + body.replace("対象: target_repo", "対象: agent-toolkit")
            )
        },
        commit_message="投入",
    )
    assert not provisional.undeliverable(metadata, body)
    (policy,) = provisional.current(notes, "").values()
    assert (policy.basis, policy.rule, policy.release) == ("誤報を防ぐ", "集計日を書く", "3.0.0")


def test_timeout_does_not_let_an_older_checkout_replace_the_matched_policies(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", files={"a": "1"}, commit_message="古い")
    older = git_repository.run_git(notes, "rev-parse", "HEAD").stdout.strip()
    (notes / "a").write_text("2", encoding="utf-8")
    git_repository.commit_all(notes, "新しい")
    provisional.current(notes, "")
    git_repository.run_git(notes, "checkout", "--detach", older)
    with pytest.raises(RuntimeError, match="より古い"):
        provisional.current(notes, "")
    launch = git_command._launch

    def stalled(command: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[bytes]:
        if "merge-base" in command:
            raise process_tree.CommandTimeoutError(command, 4)
        return launch(command, **kwargs)

    monkeypatch.setattr(git_command, "_launch", stalled)
    with pytest.raises(subprocess.TimeoutExpired):
        provisional.current(notes, "")


def test_notes_without_a_commit_have_no_policies_and_a_broken_head_is_reported(tmp_path: pathlib.Path) -> None:
    git_command.run(["init", "-q", "-b", "main", str(tmp_path)], check=True)
    assert not provisional.active(tmp_path)
    (tmp_path / ".git" / "HEAD").write_text("broken", encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError):
        provisional.active(tmp_path)
