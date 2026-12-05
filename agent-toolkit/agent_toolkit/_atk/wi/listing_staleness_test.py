# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import datetime
import json
import pathlib
import subprocess

import platformdirs
import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import listing
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit._testing.wi_listing_support import _NOTICE, _git_repository_with_old_later_commit
from agent_toolkit._testing.wi_listing_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import _setup_notes


@pytest.fixture(autouse=True)
def _git_succeeds(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if "real_git" not in request.fixturenames:
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


@pytest.fixture
def real_git() -> None:
    """実Gitを使う試験が要求し、Gitを成功させる既定の代役を外す。 pyfltr: allow-comment"""


@pytest.mark.parametrize(("queue_size", "target_count", "legacy_count"), [(5, 2, 0), (5, 1, 2)])
@pytest.mark.usefixtures("real_git")
def test_named_staleness_lists_only_requested_wis_after_migration(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], queue_size: int, target_count: int, legacy_count: int
) -> None:
    notes = _setup_notes(tmp_path)
    repository = tmp_path / "repository"
    base = _git_repository_with_old_later_commit(repository)
    names = [f"20260101-{index:06d}-001.md" for index in range(queue_size)]
    for index, name in enumerate(names):
        state = "adopted" if index == 1 else "processing"
        path = notes / state / name if index < legacy_count else entry_path(notes, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nstate: {state}\ntarget_repo: github.com/example/stale\ntype: awi\ntarget_commit: {base}\n---\n\n# item\n",
            encoding="utf-8",
        )
    wanted = names[:target_count]
    flags = [flag for name in (*wanted, wanted[0]) for flag in ("--staleness-for", name)]

    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "list", "--state=all", "--skip-pull", f"--target-repo={repository}", *flags], home=tmp_path)

    assert result.value.code == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sorted(record["filename"] for record in records) == sorted(wanted)
    assert all(record["staleness"]["status"] in {"current", "notice"} for record in records)


def test_named_staleness_honors_requested_state(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    notes = _setup_notes(tmp_path)
    name = "20260101-000000-001.md"
    path = entry_path(notes, name)
    path.parent.mkdir(parents=True)
    path.write_text("---\nstate: adopted\ntarget_repo: github.com/example/stale\ntype: awi\n---\n\n# item\n", encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "list", "--target-repo=all", "--state=active", "--skip-pull", "--staleness-for", name], home=tmp_path)
    assert result.value.code == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("name", ["20260101-000000-001.md", "../20260101-000000-001.md"])
def test_named_staleness_reports_missing_or_invalid_name(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    _setup_notes(tmp_path)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "list", "--target-repo=all", "--skip-pull", "--staleness-for", name], home=tmp_path)

    assert result.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert name in captured.err and "次の操作:" in captured.err


@pytest.mark.parametrize(("queue_size", "list_root"), [(0, None), (2, None), (0, "plans"), (0, "wi-processing-lists")])
def test_named_staleness_default_storage_lists_named_wis_or_reports_empty_queue(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    queue_size: int,
    list_root: str | None,
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_PRIVATE_NOTES", raising=False)
    data = tmp_path / "default-storage"
    monkeypatch.setattr(platformdirs, "user_data_dir", lambda *_args, **_kwargs: str(data))
    notes = data / "private-notes"
    names = [f"20260101-{index:06d}-001.md" for index in range(2)]
    month = entry_path(notes, names[0]).parent
    month.mkdir(parents=True)
    if list_root is not None:
        list_path = notes / list_root / "2026" / "01" / "01-0000_fixture.md"
        list_path.parent.mkdir(parents=True)
        list_path.write_text("# fixture\n", encoding="utf-8")
    for name in names[:queue_size]:
        (month / name).write_text(
            "---\nstate: processing\ntarget_repo: github.com/example/stale\ntype: awi\n---\n\n# item\n", encoding="utf-8"
        )

    with pytest.raises(SystemExit) as result:
        atk.main(
            ["wi", "list", "--target-repo=all", "--skip-pull", "--staleness-for", names[0], "--staleness-for", names[1]],
            home=tmp_path,
        )

    captured = capsys.readouterr()
    if queue_size:
        assert result.value.code == 0
        assert [json.loads(line)["filename"] for line in captured.out.splitlines()] == names
        assert "WIと処理対象WI一覧は0件" not in captured.err
    else:
        assert result.value.code == 1
        assert not captured.out
        assert ("WIと処理対象WI一覧は0件" in captured.err) == (list_root is None)


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("", {"status": "current", "later_commit_count": 0}),
        ("1726876800\n", {"status": "notice", "old_commit_count": 1, "later_commit_count": 1}),
        ("1726963199\n", {"status": "current", "later_commit_count": 1}),
    ],
)
def test_staleness_uses_fixed_time_and_commit_age(
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    expected: dict[str, object],
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, stdout=stdout, stderr=""),
    )
    text = "---\ntarget_commit: 0123456789abcdef\n---\n\n# item\n"
    now = datetime.datetime(2024, 9, 22, 0, 0, tzinfo=datetime.UTC)

    assert listing._staleness(text, pathlib.Path("/target/repository"), now) == expected  # pylint: disable=protected-access


def test_staleness_reports_unavailable_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 128, stdout="", stderr="bad revision"),
    )
    text = "---\ntarget_commit: missing\n---\n\n# item\n"

    assert listing._staleness(  # pylint: disable=protected-access
        text, pathlib.Path("/target/repository"), datetime.datetime.now(datetime.UTC)
    ) == {
        "status": "indeterminate",
        "reason": "history-unavailable",
    }


@pytest.mark.parametrize(
    ("target_repo_arguments", "expected"),
    [
        (["--target-repo={repository}"], _NOTICE),
        ([], _NOTICE),
        (["--target-repo=github.com/example/stale"], {"status": "indeterminate", "reason": "local-worktree-unavailable"}),
    ],
    ids=["path", "defaulted", "url"],
)
@pytest.mark.usefixtures("real_git")
def test_list_with_staleness_judges_history_in_local_worktree(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    target_repo_arguments: list[str],
    expected: dict[str, object],
) -> None:
    notes = _setup_notes(tmp_path)
    repository = tmp_path / "repository"
    base = _git_repository_with_old_later_commit(repository)
    path = entry_path(notes, "20260101-000000-001.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nstate: inbox\ntarget_repo: github.com/example/stale\ntype: awi\ntarget_commit: {base}\n---\n\n# item\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repository)
    arguments = [argument.format(repository=repository) for argument in target_repo_arguments]

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "list", "--jsonl", "--skip-pull", "--with-staleness", *arguments], home=tmp_path)

    assert exc_info.value.code == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [record["filename"] for record in records] == [path.name]
    assert records[0]["staleness"] == expected
