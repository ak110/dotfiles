import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add_question_review, background_sync, entries, frontmatter, uwi_thread
from agent_toolkit._common import wi_archive
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_add_support import _patch_cmd_add_operations
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes

_ROOT = "20261230-094153-001.md"
_OTHER_ROOT = "20261230-094153-002.md"
_CHILD = "20261230-105140-001.md"
_EXISTING = "20270101-103620-001.md"


def _write(notes: pathlib.Path, name: str, body: str = "\n# 依頼\n", **fields: object) -> pathlib.Path:
    path = entries.entry_path(notes, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"target_repo": "github.com/example/repo", "type": "awi", "state": "inbox", **fields}
    path.write_text(frontmatter.serialize_frontmatter(data, body), encoding="utf-8")
    return path


def _existing(notes: pathlib.Path, answer: str | None = None, fields: dict[str, object] | None = None) -> pathlib.Path:
    question, _, _ = uwi_thread.question_input_from_json(question_json("ブランチを消してよいですか？"), source_name="q")
    thread = uwi_thread.new_question_thread(question)
    if answer is not None:
        thread = thread.with_posts([*thread.posts, uwi_thread.user_post(answer)])
    return _write(
        notes,
        _EXISTING,
        f"\n{thread.render()}",
        **{"type": "uwi", "question_type": "choice", "origin_awi": [_ROOT], **(fields or {})},
    )


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    _write(notes, _ROOT)
    _write(notes, _OTHER_ROOT)
    _write(notes, _CHILD, origin_awi=[_ROOT])
    return notes


def _add(tmp_path: pathlib.Path, *options: str) -> int:
    path = tmp_path / "question.json"
    path.write_text(question_json("別の言い方で、ブランチを消してよいですか？"), encoding="utf-8")
    argv = ["wi", "add", "--target-repo=github.com/example/repo", "--type=uwi", "--question-file", str(path), *options]
    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert isinstance(finished.value.code, int)
    return finished.value.code


def _count(notes: pathlib.Path) -> int:
    return len(list(notes.glob("[0-9]*/[0-9]*/*.md")))


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
@pytest.mark.parametrize(("state", "answer", "status"), [("inbox", None, "未回答"), ("hold", "A", "回答あり")])
def test_open_question_from_same_origin_stops_registration(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    state: str,
    answer: str | None,
    status: str,
    dry_run: list[str],
) -> None:
    _existing(notes, answer, {"state": state})
    before = _count(notes)
    assert _add(tmp_path, "--from-wi", _CHILD, *dry_run) == 1
    error = capsys.readouterr().err
    assert all(text in error for text in (_EXISTING, "ブランチを消してよいですか？", status, f"--distinct-from {_EXISTING}"))
    assert _count(notes) == before


def test_dry_run_shows_the_question_to_continue_before_the_review_is_required(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(add_question_review, "is_agent_environment", lambda: True)
    assert _add(tmp_path, "--from-wi", _CHILD, "--dry-run") == 1
    assert "uwi-question-review" in capsys.readouterr().err
    _existing(notes)
    assert _add(tmp_path, "--from-wi", _CHILD, "--dry-run") == 1
    error = capsys.readouterr().err
    assert _EXISTING in error and "uwi-question-review" not in error


def test_confirmed_distinct_question_is_registered(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _existing(notes)
    before = _count(notes)
    assert _add(tmp_path, "--from-wi", _CHILD, "--distinct-from", _CHILD) == 1
    assert _add(tmp_path, "--from-wi", _CHILD, "--distinct-from", _EXISTING) == 0
    assert _count(notes) == before + 1
    assert "前に届けた" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"state": "adopted"}, "終了済み"),
        ({"state": "processing"}, "処理中"),
        ({"state": "adopted", "question_type": "report", "source": "user-reply"}, "終了済み"),
    ],
)
def test_closed_question_and_reply_stop_registration(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    fields: dict[str, object],
    status: str,
) -> None:
    if fields.get("question_type") == "report":
        _write(notes, _EXISTING, "\n# ブランチを消してよいですか？\n", type="uwi", origin_awi=[_ROOT], **fields)
    else:
        _existing(notes, fields=fields)
    before = _count(notes)
    assert _add(tmp_path, "--from-wi", _CHILD) == 1
    error = capsys.readouterr().err
    assert all(text in error for text in (_EXISTING, status, "atk wi reply", f"--distinct-from {_EXISTING}"))
    assert _add(tmp_path, "--from-wi", _CHILD, "--distinct-from", _EXISTING) == 0
    assert _count(notes) == before + 1


def test_question_that_started_the_awi_is_only_shown(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _existing(notes, "A", {"state": "adopted", "origin_awi": []})
    _write(notes, _ROOT, proposal_id=f"answer/{_EXISTING}/1")
    assert _add(tmp_path, "--from-wi", _CHILD) == 0
    assert _EXISTING in capsys.readouterr().err


@pytest.mark.parametrize(
    "fields",
    [
        {"question_type": "post-approval"},
        {"state": "processing", "question_type": "report"},
        {"question_type": "report", "source": "daily-notice"},
        {"question_type": "report", "source": "run-skill", "run_skill_report": "true"},
    ],
)
def test_report_is_only_shown(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str], fields: dict[str, object]
) -> None:
    if fields.get("question_type") == "report":
        _write(notes, _EXISTING, "\n# ブランチを消してよいですか？\n", type="uwi", origin_awi=[_ROOT], **fields)
    else:
        _existing(notes, fields=fields)
    assert _add(tmp_path, "--from-wi", _ROOT, "--from-wi", _OTHER_ROOT) == 0
    error = capsys.readouterr().err
    assert _EXISTING in error and "ブランチを消してよいですか？" in error


@pytest.mark.parametrize("origin", [_OTHER_ROOT, "none"])
def test_question_from_another_origin_is_registered_silently(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str], origin: str
) -> None:
    _existing(notes)
    assert _add(tmp_path, "--from-wi", origin) == 0
    assert _EXISTING not in capsys.readouterr().err


@pytest.mark.parametrize("question_type", ["report", "post-approval"])
def test_reports_are_registered_silently(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str], question_type: str
) -> None:
    _existing(notes)
    body = tmp_path / "report.md"
    body.write_text("# ブランチを消した\n\n消した。\n", encoding="utf-8")
    argv = ["wi", "add", "--target-repo=github.com/example/repo", "--type=uwi", f"--question-type={question_type}"]
    with pytest.raises(SystemExit) as finished:
        atk.main([*argv, "--body-file", str(body), "--from-wi", _ROOT], home=tmp_path, now=_FIXED_DT)
    assert finished.value.code == 0
    assert _EXISTING not in capsys.readouterr().err


@pytest.mark.usefixtures("leaf_git_commands")
def test_question_moved_to_git_history_stops_registration(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _existing(notes, fields={"state": "adopted"})
    git_repository.init_repository(notes)
    git_repository.commit_all(notes, "question")
    relative = path.relative_to(notes).as_posix()
    commit, blob = (git_repository.run_git(notes, "rev-parse", item).stdout.strip() for item in ("HEAD", f"HEAD:{relative}"))
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    record = wi_archive.Record(relative, commit, blob, parsed[0], True, None, "")
    path.unlink()
    ledger = wi_archive.ledger_path(notes, _EXISTING[:6])
    ledger.parent.mkdir()
    ledger.write_bytes(wi_archive.encode({_EXISTING: record}))
    assert _add(tmp_path, "--from-wi", _ROOT) == 1
    error = capsys.readouterr().err
    assert _EXISTING in error and "ブランチを消してよいですか？" in error


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("reachable", [True, False])
def test_question_registered_on_another_host_is_found_before_saving(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reachable: bool
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(background_sync, "finish_local_save", lambda _notes, code, **_: code)
    _write(notes, _ROOT)
    git_repository.init_repository(notes)
    git_repository.commit_all(notes, "base")
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    git_repository.run_git(notes, "remote", "add", "origin", str(remote))
    git_repository.run_git(notes, "push", "-u", "origin", "HEAD")
    other = tmp_path / "other"
    branch = git_repository.run_git(notes, "branch", "--show-current").stdout.strip()
    git_repository.run_git(tmp_path, "clone", "--branch", branch, str(remote), str(other))
    _existing(other)
    git_repository.commit_all(other, "question")
    git_repository.run_git(other, "push")
    if not reachable:
        remote.rename(tmp_path / "moved.git")
    assert _add(tmp_path, "--from-wi", _ROOT) == (1 if reachable else 0)
    error = capsys.readouterr().err
    assert (_EXISTING in error) is reachable
    assert ("手元にある質問だけで重複を確かめる" in error) is not reachable


def test_config_approval_from_same_origin_is_still_registered(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _existing(notes)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    before = _count(notes)
    target = ["--target-repo", "github.com/example/repo", "--from-wi", _CHILD, "--reason", "試験"]
    with pytest.raises(SystemExit) as finished:
        atk.main(["config", "approval-request", *target, "--", "set", "claude_code_mode", "false"], home=tmp_path)
    assert finished.value.code == 0
    assert _count(notes) == before + 1
