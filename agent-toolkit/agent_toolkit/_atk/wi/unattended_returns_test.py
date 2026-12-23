"""処理中から戻ったまま次の一手がないAWIの警告が、2つの選定のコマンドで出ることを確かめる。  pyfltr: allow-comment"""

import json
import pathlib
import types
import typing
from collections.abc import Callable

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import lane_claims, lane_records
from agent_toolkit._atk.loop import cli, runner
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import delegated_session, private_notes
from agent_toolkit._testing import git_repository, wi_entry_files

_REPO = "github.com/test/selection"
_ASSIGNED, _URGENT, _NORMAL, _COOLDOWN, _MERGE = [f"20261023-100000-{index:03d}.md" for index in range(1, 6)]
_NOTICE = "次の一手も待ちもない未割当WIがある: "

type Flagged = Callable[[], set[str]]


def _write(notes: pathlib.Path, name: str, **metadata: object) -> None:
    state = str(metadata.get("state", "inbox"))
    frontmatter = {"state": state, "type": "awi", "target_repo": _REPO, "target_branch": "main", **metadata}
    wi_entry_files.entry_path(notes, name, state=state).write_text(
        "---\n" + yaml.safe_dump(frontmatter) + "---\n\n# 対象\n", encoding="utf-8"
    )


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    repo = git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", origin="https://github.com/test/selection.git", commit_message="基点"
    )
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git_repository.run_git(repo, "branch", "--set-upstream-to=origin/main", "main")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="キュー")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    branches = {"branches": ["main"], "default_branch": "main"}
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({_REPO: {"path": str(repo), "edit": "allow", "process_loop": True, **branches}}),
    )
    _write(notes, _ASSIGNED, state="processing")
    _write(notes, _URGENT)
    _write(notes, _NORMAL)
    git_repository.commit_all(notes, "交代前のキュー")
    monkeypatch.setattr(lane_records, "list_resources", lambda: {"records": [], "errors": []})
    return notes


@pytest.fixture(name="flagged")
def _flagged(notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> Flagged:
    """単回の選定の候補を出し、警告に挙がったWIを返す。  pyfltr: allow-comment"""
    assert notes.is_dir()
    argv = ["wi", "list", "--state=processable", "--selection-candidates", "--jsonl", "--skip-pull"]

    def run() -> set[str]:
        return _warned(capsys, [*argv, f"--target-repo={tmp_path / 'repo'}"])

    return run


def _warned(capsys: pytest.CaptureFixture[str], argv: list[str]) -> set[str]:
    capsys.readouterr()
    with pytest.raises(SystemExit) as ended:
        atk.main(argv)
    captured = capsys.readouterr()
    assert ended.value.code == 0, captured.err
    assert _NOTICE not in captured.out
    lines = [line for line in captured.err.splitlines() if _NOTICE in line]
    assert len(lines) <= 1
    return set(lines[0].partition(_NOTICE)[2].split("、")) if lines else set()


_STEP = "- 次の一手: 再表示の短縮をやめHTMLを再利用する案を試す。判定: 初回7組の所要が非悪化。担当: 次のレーン。契機: 次の選定"


def _transition(notes: pathlib.Path, name: str, subject: str, *, body: str = "", **metadata: object) -> None:
    path = wi_entry_files.entry_path(notes, name)
    text = path.read_text(encoding="utf-8")
    meta = yaml.safe_load(text.split("---\n")[1])
    meta.update(metadata)
    path.write_text("---\n" + yaml.safe_dump(meta) + "---\n\n# 対象\n" + body, encoding="utf-8")
    git_repository.commit_all(notes, subject)


def _cycle(notes: pathlib.Path, name: str, returned: str, *, body: str = "", **metadata: object) -> None:
    _transition(notes, name, transitions._transition_commit_message("start-processing", 1, None), body=body, state="processing")
    _transition(notes, name, returned, body=body, state="inbox", **metadata)


def _release_subject(*actions: lease.Action) -> str:
    changes = [types.SimpleNamespace(verdict=types.SimpleNamespace(action=action)) for action in actions]
    return lease._commit_message(typing.cast("list[lease.Change]", changes))


def test_returned_wi_without_next_step_is_flagged_until_recorded(notes: pathlib.Path, flagged: Flagged) -> None:
    returned = transitions._transition_commit_message("return-to-inbox", 1, None)
    _cycle(notes, _URGENT, returned, body="\n## 処理結果\n\n- 設計案Aは不成立\n")
    _cycle(notes, _NORMAL, _release_subject(lease.Action.RELEASE, lease.Action.UPDATE))

    assert flagged() == {_URGENT, _NORMAL}

    incomplete = "\n## 処理結果\n\n- 設計案Aは不成立\n- 次の一手: 別案を試す\n"
    _transition(notes, _URGENT, "chore: edit wi item", body=incomplete)
    _transition(notes, _NORMAL, "chore: edit wi item", body=f"\n## 処理結果\n\n{_STEP}\n")
    assert flagged() == {_URGENT}


def test_next_step_written_before_the_return_counts_but_an_older_cycle_does_not(notes: pathlib.Path, flagged: Flagged) -> None:
    returned = transitions._transition_commit_message("return-to-inbox", 1, None)
    body = f"\n## 処理結果\n\n{_STEP}\n"
    _transition(notes, _URGENT, transitions._transition_commit_message("start-processing", 1, None), state="processing")
    _transition(notes, _URGENT, "chore: edit wi item", body=body)
    _transition(notes, _URGENT, returned, body=body, state="inbox")
    assert flagged() == set()

    _cycle(notes, _URGENT, returned, body=body)
    assert flagged() == {_URGENT}


def test_external_wait_and_unrelated_release_are_not_flagged(notes: pathlib.Path, flagged: Flagged) -> None:
    returned = transitions._transition_commit_message("return-to-inbox", 1, None)
    _cycle(notes, _URGENT, returned, cooldown_until="2000-01-01T00:00:00+00:00", cooldown_recheck=1)
    _transition(notes, _NORMAL, transitions._transition_commit_message("start-processing", 1, None), state="processing")
    _transition(notes, _NORMAL, _release_subject(lease.Action.RELEASE, lease.Action.UPDATE))
    _transition(notes, _NORMAL, returned, state="inbox", depends_on=[_ASSIGNED])
    _transition(notes, _NORMAL, "chore: edit wi item", depends_on=[])
    assert flagged() == {_NORMAL}


def test_unassigned_wi_is_flagged_only_after_its_delegate_took_over(
    notes: pathlib.Path,
    flagged: Flagged,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """担当が引き継ぐ前に割り当てをやめたWIは、試して戻したものに数えない。  pyfltr: allow-comment"""
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args, **_kwargs: notes)
    for name in (*delegated_session.CURRENT_CONVERSATION_ENVS, delegated_session.OWNER_SESSION_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    callers = frozenset({"parent"})
    assert lane_claims.claim([_URGENT, _NORMAL], callers).started == (_URGENT, _NORMAL)

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "worker")
    monkeypatch.setenv(delegated_session.OWNER_SESSION_ENV, "parent")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "start-processing", _NORMAL, f"--target-repo={_REPO}"])
    assert result.value.code == 0
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    monkeypatch.delenv(delegated_session.OWNER_SESSION_ENV)
    assert lane_claims.release([_URGENT, _NORMAL], callers) == [_URGENT, _NORMAL]

    assert flagged() == {_NORMAL}


def test_process_loop_candidates_warn_until_the_wi_is_assigned(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "supervisor"
    directory.mkdir()
    (directory / "state.json").write_text(json.dumps({"orchestrator": "first", "supervisor_id": "sup"}), encoding="utf-8")
    monkeypatch.setattr(runner, "root", lambda: directory)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    argv = ["wi", "process-loop", "candidates"]
    assert _warned(capsys, argv) == set()
    _cycle(notes, _URGENT, _release_subject(lease.Action.RELEASE))
    assert _warned(capsys, argv) == {_URGENT}

    record = {"lane": "lane-01", "ready": True, "wis": [_URGENT], "base_branch": "main"}
    monkeypatch.setattr(
        lane_records,
        "list_resources",
        lambda: {"records": [{"record_path": str(tmp_path / "lane-01.json"), "record": record}], "errors": []},
    )
    assert _warned(capsys, argv) == set()


def test_wis_that_cannot_start_now_are_not_flagged(notes: pathlib.Path, flagged: Flagged) -> None:
    returned = transitions._transition_commit_message("return-to-inbox", 1, None)
    _write(notes, _COOLDOWN)
    _write(notes, _MERGE, source="implement", merge_branch="proposal")
    git_repository.commit_all(notes, "候補を足す")
    _cycle(notes, _COOLDOWN, returned)
    _transition(notes, _COOLDOWN, "chore: edit wi item", cooldown_until="2099-01-01T00:00:00+00:00")
    _cycle(notes, _MERGE, returned)
    assert flagged() == set()


def test_reopened_finished_wi_is_not_a_return_from_processing(notes: pathlib.Path, flagged: Flagged) -> None:
    _transition(notes, _URGENT, transitions._transition_commit_message("start-processing", 1, None), state="processing")
    _transition(notes, _URGENT, transitions._transition_commit_message("adopt", 1, None), state="adopted")
    _transition(notes, _URGENT, transitions._transition_commit_message("return-to-inbox", 1, None), state="inbox")
    assert flagged() == set()
