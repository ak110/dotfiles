import argparse
import json
import pathlib

import pytest
import yaml
from agent_toolkit._atk import run_script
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
    _write(notes, _URGENT, priority="urgent")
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
    assert [(row["wi"], row["priority"]) for row in result["unassigned"]] == [(_URGENT, "urgent"), (_NORMAL, "normal")]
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
