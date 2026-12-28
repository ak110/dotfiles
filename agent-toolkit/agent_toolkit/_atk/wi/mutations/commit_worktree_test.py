import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._testing import git_repository


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.0,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.418秒。"),
)
@pytest.mark.parametrize("action", ["adopt", "reject"])
@pytest.mark.parametrize("case", ["resolved", "missing-worktree", "missing-revision"])
def test_commit_transition_from_outside_worktree(
    action: str,
    case: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = tmp_path / "notes"
    target = tmp_path / "target"
    outside = tmp_path / "outside"
    outside.mkdir()

    for directory in (notes, target):
        directory.mkdir()
        git_repository.init_repository(directory, initial_branch="main")
    source = notes / "2026/10/entry.md"
    source.parent.mkdir(parents=True)
    original = (
        "---\nstate: processing\ntarget_repo: github.com/example/target\ntype: awi\n"
        f"target_commit: {'a' * 40}\nsource: test\n---\n\n要求\n"
    )
    source.write_text(original, encoding="utf-8")
    git_repository.git_output(notes, "add", ".")
    git_repository.git_output(notes, "commit", "-q", "-m", "base")
    (target / "content.txt").write_text("反映済み\n", encoding="utf-8")
    git_repository.git_output(target, "add", ".")
    git_repository.git_output(target, "commit", "-q", "-m", "要求を反映する")
    git_repository.git_output(target, "remote", "add", "origin", "https://github.com/example/target.git")
    oid = git_repository.git_output(target, "rev-parse", "HEAD")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.chdir(outside)
    target_argument = "github.com/example/target" if case == "missing-worktree" else str(target)
    revision = "no-such-revision" if case == "missing-revision" else oid

    with pytest.raises(SystemExit) as captured:
        atk.main(["wi", action, "entry.md", "--target-repo", target_argument, "--commit", revision], home=tmp_path)

    output = capsys.readouterr()
    if case == "resolved":
        assert captured.value.code == 0, output
        text = source.read_text(encoding="utf-8")
        assert f"state: {'adopted' if action == 'adopt' else 'rejected'}\n" in text
        short = git_repository.git_output(target, "rev-parse", "--short", oid)
        assert f"- 対応commit: {short}\n" in text
        assert "- 対応commit件名: 要求を反映する" in text
        assert oid not in text
        assert "target_commit:" not in text
        assert "- 対応commit作成者日時:" not in text
        assert source.exists()
    else:
        assert captured.value.code == 2, output
        assert source.read_text(encoding="utf-8") == original
        assert not (notes / "adopted/entry.md").exists()
        assert not (notes / "rejected/entry.md").exists()


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("bulk", [False, True], ids=["named", "bulk"])
@pytest.mark.parametrize("trailer", [True, False])
def test_adopt_without_commit_records_commit_found_by_wi_trailer(
    trailer: bool, bulk: bool, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes, target, source = _notes_and_target(tmp_path)
    other = source.with_name("other.md")
    other.write_text(source.read_text(encoding="utf-8").replace("example/target", "example/other"), encoding="utf-8")
    git_repository.git_output(notes, "add", ".")
    git_repository.git_output(notes, "commit", "-q", "-m", "base")
    (target / "content.txt").write_text("反映済み\n", encoding="utf-8")
    git_repository.git_output(target, "add", ".")
    message = "feat: 要求を反映する\n\nWI: entry.md" if trailer else "feat: 要求を反映する\n\nWI: other.md"
    git_repository.git_output(target, "commit", "-q", "-m", message)
    git_repository.git_output(target, "remote", "add", "origin", "https://github.com/example/target.git")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))

    with pytest.raises(SystemExit) as captured:
        atk.main(
            [
                "wi",
                "adopt",
                *(["--all", "--yes"] if bulk else ["entry.md"]),
                "--target-repo",
                str(target),
            ],
            home=tmp_path,
        )

    assert captured.value.code == 0, capsys.readouterr()
    text = source.read_text(encoding="utf-8")
    assert ("- 対応commit件名: feat: 要求を反映する" in text) is trailer
    assert "adopted_at:" in text
    assert "adopted_components:" not in text
    assert "state: processing\n" in other.read_text(encoding="utf-8")


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("specified", ["marked", "unmarked"])
def test_adopt_with_commit_also_records_commits_found_by_wi_trailer(
    specified: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes, target, source = _notes_and_target(tmp_path)
    git_repository.git_output(notes, "add", ".")
    git_repository.git_output(notes, "commit", "-q", "-m", "base")
    oids = []
    for index in range(3):
        (target / f"part{index}.txt").write_text(f"{index}\n", encoding="utf-8")
        git_repository.git_output(target, "add", ".")
        git_repository.git_output(target, "commit", "-q", "-m", f"fix: 部分{index}\n\nWI: entry.md")
        oids.append(git_repository.git_output(target, "rev-parse", "HEAD"))
    (target / "extra.txt").write_text("印なし\n", encoding="utf-8")
    git_repository.git_output(target, "add", ".")
    git_repository.git_output(target, "commit", "-q", "-m", "chore: 印の無い補足")
    unmarked = git_repository.git_output(target, "rev-parse", "HEAD")
    git_repository.git_output(target, "remote", "add", "origin", "https://github.com/example/target.git")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    revision = oids[2] if specified == "marked" else unmarked

    with pytest.raises(SystemExit) as captured:
        atk.main(["wi", "adopt", "entry.md", "--target-repo", str(target), f"--commit={revision}"], home=tmp_path)

    assert captured.value.code == 0, capsys.readouterr()
    text = source.read_text(encoding="utf-8")
    expected = [*oids, *([unmarked] if specified == "unmarked" else [])]
    recorded = [line.removeprefix("- 対応commit: ") for line in text.splitlines() if line.startswith("- 対応commit: ")]
    assert recorded == [git_repository.git_output(target, "rev-parse", "--short", oid) for oid in expected]


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    "query",
    [("rev-parse", "--show-toplevel"), ("remote", "get-url", "origin"), ("log", "--reverse")],
    ids=["worktree", "origin", "commits"],
)
def test_adopt_changes_nothing_when_a_query_times_out(
    query: tuple[str, ...], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes, target, source = _notes_and_target(tmp_path)
    git_repository.commit_all(notes, "base")
    (target / "content.txt").write_text("反映済み\n", encoding="utf-8")
    git_repository.commit_all(target, "feat: 要求を反映する\n\nWI: entry.md")
    git_repository.git_output(target, "remote", "add", "origin", "https://github.com/example/target.git")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.chdir(target)
    original = source.read_bytes()
    git_repository.time_out(monkeypatch, *query)

    with pytest.raises(SystemExit) as captured:
        atk.main(["wi", "adopt", "entry.md", "--target-repo", "github.com/example/target"], home=tmp_path)

    err = capsys.readouterr().err
    assert captured.value.code == 1, err
    assert query[0] in err
    assert "再実行" in err
    assert source.read_bytes() == original
    assert git_repository.git_output(notes, "log", "--format=%s") == "base"


def _notes_and_target(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    notes = tmp_path / "notes"
    target = tmp_path / "target"
    for directory in (notes, target):
        directory.mkdir()
        git_repository.init_repository(directory, initial_branch="main")
    source = notes / "2026/10/entry.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        "---\nstate: processing\ntarget_repo: github.com/example/target\ntype: awi\nsource: test\n---\n\n要求\n",
        encoding="utf-8",
    )
    return notes, target, source
