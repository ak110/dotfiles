import argparse
import io
import json
import pathlib
import types
import typing

import pytest
import yaml
from agent_toolkit import atk
from agent_toolkit._atk import lane_claims, lane_records, run_script
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import delegated_session, private_notes
from agent_toolkit._testing import git_repository, wi_entry_files

_REPO = "github.com/test/selection"
_ASSIGNED, _URGENT, _NORMAL, _COOLDOWN, _DEPENDENT, _MERGE, _OTHER_REPO, _OTHER_BRANCH, _MERGE_OTHER_SOURCE = [
    f"20261023-100000-{index:03d}.md" for index in range(1, 10)
]


def _write(notes: pathlib.Path, name: str, **metadata: object) -> None:
    state = str(metadata.get("state", "inbox"))
    frontmatter = {"state": state, "type": "awi", "target_repo": _REPO, "target_branch": "main", **metadata}
    wi_entry_files.entry_path(notes, name, state=state).write_text(
        "---\n" + yaml.safe_dump(frontmatter) + "---\n\n# 対象\n", encoding="utf-8"
    )


def _selection(path: pathlib.Path, name: str = _ASSIGNED, *, include_urgent: bool = False) -> None:
    names = [name, _URGENT] if include_urgent else [name]
    path.write_text(
        yaml.safe_dump(
            {
                "選定": [
                    {
                        "WI": name,
                        "レーン": "lane-01",
                        "鮮度": {"status": "current", "later_commit_count": 0},
                    }
                    for name in names
                ],
                "レーン順序": [
                    {"レーン": "lane-01", "段階": 1, "着手前に必要なレーン": [], "先行レーン": [], "統合状態": "未統合"}
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )


@pytest.fixture
def queue(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    repo = git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", origin="https://github.com/test/selection.git", commit_message="基点"
    )
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git_repository.run_git(repo, "branch", "--set-upstream-to=origin/main", "main")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="キュー")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({_REPO: {"path": str(repo), "branches": ["main", "release"], "default_branch": "main", "edit": "allow"}}),
    )
    _write(notes, _ASSIGNED, state="processing")
    _write(notes, _URGENT)
    _write(notes, _NORMAL)
    _write(notes, _COOLDOWN, cooldown_until="2099-01-01T00:00:00+00:00")
    _write(notes, _DEPENDENT, depends_on=["20261023-124500-001.md"])
    _write(notes, _MERGE, source="implement", merge_branch="proposal")
    _write(notes, _MERGE_OTHER_SOURCE, source="add-awi-by-user", merge_branch="proposal-2")
    _write(notes, _OTHER_REPO, target_repo="github.com/other/repo")
    _write(notes, _OTHER_BRANCH, target_branch="release")
    git_repository.commit_all(notes, "交代前のキュー")
    chosen = tmp_path / "selection.yaml"
    _selection(chosen)
    return repo, notes, chosen


def _command(repo: pathlib.Path, selected: pathlib.Path, *args: str) -> int:
    return run_script.dispatch(
        argparse.Namespace(
            script_name="pick-wi-check",
            script_args=["--", str(selected), "--work-dir", str(repo), "--unassigned-ready", *args],
        )
    )


def test_successor_finds_unassigned_ready_before_and_after_assignment(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes, selected = queue
    deferred = tmp_path / "handoff.md"
    deferred.write_text(
        f"# 引き継ぎ\n\n- {_URGENT}: 配分延期。理由: 実行枠待ち。見直し条件: レーンの終了通知。\n", encoding="utf-8"
    )
    before = selected.read_bytes()
    head = git_repository.git_output(notes, "rev-parse", "HEAD")
    assert _command(repo, selected, "--deferral-record", str(deferred)) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["target_repo"], result["target_branch"]) == (_REPO, "main")
    assert [row["wi"] for row in result["unassigned"]] == [_URGENT, _NORMAL]
    assert result["unassigned"][0]["deferral_records"] == [f"{deferred}:3"]
    assert result["unassigned"][1]["deferral_records"] == []
    assert selected.read_bytes() == before

    _selection(selected, include_urgent=True)
    _write(notes, _COOLDOWN, cooldown_until="2000-01-01T00:00:00+00:00")
    status = git_repository.git_output(notes, "status", "--porcelain")
    assert _command(repo, selected) == 0
    output = json.loads(capsys.readouterr().out)
    assert [row["wi"] for row in output["unassigned"]] == [_NORMAL, _COOLDOWN]
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == head
    assert git_repository.git_output(notes, "status", "--porcelain") == status


@pytest.mark.parametrize(
    "empty_selection",
    [
        "選定: []\n",
        "選定: []\nレーンの所要時間: []\n初回配分: {候補WI: [], レーン割当: {}, 不可分成分: []}\n",
    ],
)
def test_successor_finds_first_assignment_from_empty_selection(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str], empty_selection: str
) -> None:
    repo, _notes, selected = queue
    selected.write_text(empty_selection, encoding="utf-8")
    assert _command(repo, selected) == 0
    output = json.loads(capsys.readouterr().out)
    assert (output["target_repo"], output["target_branch"]) == (_REPO, "main")
    assert [row["wi"] for row in output["unassigned"]] == [_URGENT, _NORMAL]
    assert selected.read_text(encoding="utf-8") == empty_selection

    _selection(selected, include_urgent=True)
    assert _command(repo, selected) == 0
    assert [row["wi"] for row in json.loads(capsys.readouterr().out)["unassigned"]] == [_NORMAL]


@pytest.mark.parametrize("problem", ["missing", "invalid", "invalid_empty", "wrong_branch", "wrong_repo"])
def test_unknown_assignment_is_not_an_empty_result(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str], problem: str
) -> None:
    repo, _notes, selected = queue
    if problem == "missing":
        selected.unlink()
    elif problem == "invalid":
        selected.write_text("選定: [", encoding="utf-8")
    elif problem == "invalid_empty":
        selected.write_text("選定: []\n不明な欄: []\n", encoding="utf-8")
    else:
        _selection(selected, _OTHER_BRANCH if problem == "wrong_branch" else _OTHER_REPO)
    assert _command(repo, selected) == 2
    output = capsys.readouterr()
    assert not output.out and "復元" in output.err


def test_successful_empty_candidate_stdout_is_valid_selection_input(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _repo, _notes, saved = queue
    repo = git_repository.init_repository(tmp_path / "empty", origin="https://github.com/test/empty.git", commit_message="基点")
    with pytest.raises(SystemExit) as ended:
        atk.main(
            ["wi", "list", "--state=processable", "--selection-candidates", "--jsonl", "--skip-pull", f"--target-repo={repo}"]
        )
    assert ended.value.code == 0
    captured = capsys.readouterr()
    assert not captured.out and "選定候補は0件" in captured.err
    candidates = tmp_path / "empty.jsonl"
    candidates.write_text(captured.out, encoding="utf-8")
    judgment = tmp_path / "judgment.yaml"
    judgment.write_text("選定: []\n", encoding="utf-8")
    argv = [
        "--",
        str(judgment),
        "--work-dir",
        str(repo),
        "--generate",
        "--candidate-file",
        str(candidates),
        "--output",
        str(saved),
    ]
    assert run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=argv)) == 0
    assert yaml.safe_load(saved.read_text(encoding="utf-8"))["選定"] == []


def test_a_saved_deferral_field_stays_readable_when_wis_are_added(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """以前の判断入力が保存した見送りの理由があっても、選定原本へ追加でき、理由は変わらない。  pyfltr: allow-comment"""
    repo, _notes, saved = queue
    document = yaml.safe_load(saved.read_text(encoding="utf-8"))
    document |= {"レーン上限の候補数": 1, "古い候補の見送り": {_URGENT: ["初回の理由"]}}
    saved.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    addition = {"選定": [{"WI": _NORMAL, "レーン": "lane-01"}]}
    monkeypatch.setattr("sys.stdin", io.StringIO(yaml.safe_dump(addition, allow_unicode=True)))
    argv = ["--", str(saved), "--work-dir", str(repo), "--merge", "-", "--output", str(saved), "--wi", _NORMAL]
    assert run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=argv)) == 0, capsys.readouterr().err
    merged = yaml.safe_load(saved.read_text(encoding="utf-8"))
    assert [row["WI"] for row in merged["選定"]] == [_ASSIGNED, _NORMAL]
    assert merged["古い候補の見送り"] == {_URGENT: ["初回の理由"]}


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


def test_returned_wi_without_next_step_is_flagged_until_recorded(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes, selected = queue
    returned = transitions._transition_commit_message("return-to-inbox", 1, None)
    _cycle(notes, _URGENT, returned, body="\n## 処理結果\n\n- 設計案Aは不成立\n")
    _cycle(notes, _NORMAL, _release_subject(lease.Action.RELEASE, lease.Action.UPDATE))

    assert _command(repo, selected) == 0
    rows = {row["wi"]: row for row in json.loads(capsys.readouterr().out)["unassigned"]}
    assert set(rows) == {_URGENT, _NORMAL}
    for row in rows.values():
        assert "次の一手:" in row["next_action"] and row["unattended_return"]

    incomplete = "\n## 処理結果\n\n- 設計案Aは不成立\n- 次の一手: 別案を試す\n"
    _transition(notes, _URGENT, "chore: edit wi item", body=incomplete)
    _transition(notes, _NORMAL, "chore: edit wi item", body=f"\n## 処理結果\n\n{_STEP}\n")
    assert _command(repo, selected) == 0
    rows = {row["wi"]: row for row in json.loads(capsys.readouterr().out)["unassigned"]}
    assert "unattended_return" in rows[_URGENT]
    assert "unattended_return" not in rows[_NORMAL] and "next_action" not in rows[_NORMAL]


def test_next_step_written_before_the_return_counts_but_an_older_cycle_does_not(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes, selected = queue
    returned = transitions._transition_commit_message("return-to-inbox", 1, None)
    body = f"\n## 処理結果\n\n{_STEP}\n"
    _transition(notes, _URGENT, transitions._transition_commit_message("start-processing", 1, None), state="processing")
    _transition(notes, _URGENT, "chore: edit wi item", body=body)
    _transition(notes, _URGENT, returned, body=body, state="inbox")
    assert _command(repo, selected) == 0
    rows = {row["wi"]: row for row in json.loads(capsys.readouterr().out)["unassigned"]}
    assert "unattended_return" not in rows[_URGENT]

    _cycle(notes, _URGENT, returned, body=body)
    assert _command(repo, selected) == 0
    rows = {row["wi"]: row for row in json.loads(capsys.readouterr().out)["unassigned"]}
    assert "unattended_return" in rows[_URGENT]


def test_external_wait_and_unrelated_release_are_not_flagged(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes, selected = queue
    returned = transitions._transition_commit_message("return-to-inbox", 1, None)
    _cycle(notes, _URGENT, returned, cooldown_until="2000-01-01T00:00:00+00:00", cooldown_recheck=1)
    _transition(notes, _NORMAL, transitions._transition_commit_message("start-processing", 1, None), state="processing")
    _transition(notes, _NORMAL, _release_subject(lease.Action.RELEASE, lease.Action.UPDATE))
    _transition(notes, _NORMAL, returned, state="inbox", depends_on=[_ASSIGNED])
    _transition(notes, _NORMAL, "chore: edit wi item", depends_on=[])
    assert _command(repo, selected) == 0
    rows = {row["wi"]: row for row in json.loads(capsys.readouterr().out)["unassigned"]}
    assert "unattended_return" not in rows[_URGENT]
    assert "unattended_return" in rows[_NORMAL]


def test_unassigned_wi_is_flagged_only_after_its_delegate_took_over(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """担当が引き継ぐ前に割り当てをやめたWIは、試して戻したものに数えない。  pyfltr: allow-comment"""
    repo, notes, selected = queue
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
    capsys.readouterr()

    assert _command(repo, selected) == 0
    rows = {row["wi"]: row for row in json.loads(capsys.readouterr().out)["unassigned"]}
    assert "unattended_return" not in rows[_URGENT] and "unattended_return" in rows[_NORMAL]


def test_selection_addition_warns_unattended_returns_even_without_new_lane(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, notes, saved = queue
    _cycle(notes, _URGENT, _release_subject(lease.Action.RELEASE))
    monkeypatch.setattr(lane_records, "list_resources", lambda: {"records": [], "errors": []})
    judgment = tmp_path / "judgment.yaml"
    judgment.write_text(
        yaml.safe_dump({"選定": [{"WI": _ASSIGNED, "レーン": "lane-01"}]}, allow_unicode=True), encoding="utf-8"
    )
    argv = ["--", str(judgment), "--work-dir", str(repo), "--generate", "--output", str(saved), "--wi", _ASSIGNED]
    assert run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=argv)) == 0
    assert "次の一手も待ちもない未割当WIがある: " + _URGENT in capsys.readouterr().err

    addition = {"選定": [{"WI": _NORMAL, "レーン": "lane-01"}]}
    monkeypatch.setattr("sys.stdin", io.StringIO(yaml.safe_dump(addition, allow_unicode=True)))
    argv = ["--", str(saved), "--work-dir", str(repo), "--merge", "-", "--output", str(saved), "--wi", _NORMAL]
    assert run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=argv)) == 0
    assert _URGENT in capsys.readouterr().err

    addition = {"選定": [{"WI": _URGENT, "レーン": "lane-01"}]}
    monkeypatch.setattr("sys.stdin", io.StringIO(yaml.safe_dump(addition, allow_unicode=True)))
    argv = ["--", str(saved), "--work-dir", str(repo), "--merge", "-", "--output", str(saved), "--wi", _URGENT]
    assert run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=argv)) == 0
    assert "次の一手も待ちもない" not in capsys.readouterr().err


def test_reopened_finished_wi_is_not_a_return_from_processing(
    queue: tuple[pathlib.Path, pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes, selected = queue
    _transition(notes, _URGENT, transitions._transition_commit_message("start-processing", 1, None), state="processing")
    _transition(notes, _URGENT, transitions._transition_commit_message("adopt", 1, None), state="adopted")
    _transition(notes, _URGENT, transitions._transition_commit_message("return-to-inbox", 1, None), state="inbox")
    assert _command(repo, selected) == 0
    rows = {row["wi"]: row for row in json.loads(capsys.readouterr().out)["unassigned"]}
    assert "unattended_return" not in rows[_URGENT]
