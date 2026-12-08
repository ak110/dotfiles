import datetime
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi.mutations import transitions as mutation_transitions
from agent_toolkit._testing.wi_add_support import _patch_cmd_add_operations
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit._testing.wi_mutations_support import _disable_transition_git
from agent_toolkit._testing.wi_mutations_transitions_support import _set_agent_environment
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file

_PROCEDURE = "## 再確認の手順\n\n`gh release list`で上流の版の公開を確かめる\n"
_DAY = datetime.timedelta(hours=24)


def _metadata(path: pathlib.Path) -> dict[str, object]:
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    return parsed[0]


def _deadline(path: pathlib.Path) -> datetime.datetime:
    return datetime.datetime.fromisoformat(str(_metadata(path)["cooldown_until"]))


def _run(tmp_path: pathlib.Path, argv: list[str]) -> int:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", *argv], home=tmp_path, now=_FIXED_DT)
    return int(exc_info.value.code or 0)


@pytest.fixture
def notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    _set_agent_environment(monkeypatch, agent=False)
    return _setup_notes(tmp_path)


def _start(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["entry.md"], now=_FIXED_DT)


def test_return_recheck_sets_deadline_a_day_later_and_counts_without_reason(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, notes: pathlib.Path
) -> None:
    path = _write_awi_file(notes, "entry.md", body=f"要求\n\n{_PROCEDURE}")
    _start(notes, monkeypatch)

    assert _run(tmp_path, ["return-to-inbox", "entry.md", "--recheck"]) == 0

    metadata = _metadata(path)
    assert metadata["state"] == "inbox"
    assert _deadline(path) == _FIXED_DT.astimezone(datetime.UTC) + _DAY
    assert str(metadata["cooldown_recheck"]) == "1"
    assert "cooldown_reason" not in metadata


def test_edit_recheck_counts_each_wait_again(tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    path = _write_awi_file(notes, "entry.md", body=f"要求\n\n{_PROCEDURE}")

    before = datetime.datetime.now(datetime.UTC)
    assert _run(tmp_path, ["edit", "entry.md", "--recheck"]) == 0
    after = datetime.datetime.now(datetime.UTC)
    assert before.replace(microsecond=0) + _DAY <= _deadline(path) <= after + _DAY
    assert str(_metadata(path)["cooldown_recheck"]) == "1"

    assert _run(tmp_path, ["edit", "entry.md", "--recheck"]) == 0
    metadata = _metadata(path)
    assert str(metadata["cooldown_recheck"]) == "2"
    assert "cooldown_reason" not in metadata


def test_known_deadline_replaces_recheck_count(tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    path = _write_awi_file(notes, "entry.md", body=f"要求\n\n{_PROCEDURE}")
    assert _run(tmp_path, ["edit", "entry.md", "--recheck"]) == 0

    argv = ["edit", "entry.md", "--cooldown-until", "2999-01-01T00:00:00+00:00", "--cooldown-reason", "公開予定日の告知"]
    assert _run(tmp_path, argv) == 0

    metadata = _metadata(path)
    assert metadata["cooldown_reason"] == "公開予定日の告知"
    assert "cooldown_recheck" not in metadata


def test_add_recheck_saves_first_wait(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], notes: pathlib.Path
) -> None:
    _patch_cmd_add_operations(monkeypatch)
    body = tmp_path / "body.md"
    body.write_text(f"{AGENT_AWI_BODY}\n\n{_PROCEDURE}", encoding="utf-8")
    capsys.readouterr()

    assert _run(tmp_path, ["add", "--target-repo", "github.com/example/repo", "--body-file", str(body), "--recheck"]) == 0

    # 成功出力は根拠の「未記録」ではなく、再確認の待ちと回数を示す。  # pyfltr: allow-comment
    out = capsys.readouterr().out
    assert "cooldown_reason" not in out
    assert "    cooldown_recheck: 1（時刻の分からない出来事の再確認待ち。数値は待ち直した回数）" in out.splitlines()

    (path,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    metadata = _metadata(path)
    assert metadata["state"] == "inbox"
    assert _deadline(path) == _FIXED_DT.astimezone(datetime.UTC) + _DAY
    assert str(metadata["cooldown_recheck"]) == "1"
    assert "cooldown_reason" not in metadata


def _saved_entries(notes: pathlib.Path) -> dict[pathlib.Path, bytes]:
    return {path: path.read_bytes() for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")}


@pytest.mark.parametrize("operation", ["return-to-inbox", "edit", "add"])
@pytest.mark.parametrize(
    ("procedure", "extra", "message"),
    [
        pytest.param(False, ["--recheck"], "## 再確認の手順", id="without-procedure"),
        pytest.param(
            True,
            ["--recheck", "--cooldown-until", "2999-01-01T00:00:00+00:00", "--cooldown-reason", "告知"],
            "--recheckと--cooldown-untilは同時に指定できません",
            id="with-known-deadline",
        ),
        pytest.param(True, ["--cooldown-until", "2999-01-01T00:00:00+00:00"], "期限の時刻の根拠", id="deadline-without-reason"),
    ],
)
def test_invalid_cooldown_is_rejected_without_saving(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    notes: pathlib.Path,
    operation: str,
    procedure: bool,
    extra: list[str],
    message: str,
) -> None:
    body = f"要求\n\n{_PROCEDURE}" if procedure else "要求"
    if operation == "add":
        _patch_cmd_add_operations(monkeypatch)
        body_file = tmp_path / "body.md"
        body_file.write_text(f"{AGENT_AWI_BODY}\n\n{_PROCEDURE if procedure else ''}", encoding="utf-8")
        argv = ["add", "--target-repo", "github.com/example/repo", "--body-file", str(body_file)]
    else:
        _write_awi_file(notes, "entry.md", body=body)
        if operation == "return-to-inbox":
            _start(notes, monkeypatch)
        argv = [operation, "entry.md"]
    saved = _saved_entries(notes)
    capsys.readouterr()

    assert _run(tmp_path, [*argv, *extra]) != 0

    assert _saved_entries(notes) == saved
    assert message in capsys.readouterr().err


def test_return_recheck_after_restart_counts_the_wait_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, notes: pathlib.Path
) -> None:
    path = _write_awi_file(notes, "entry.md", body=f"要求\n\n{_PROCEDURE}")
    _start(notes, monkeypatch)
    assert _run(tmp_path, ["return-to-inbox", "entry.md", "--recheck"]) == 0
    _start(notes, monkeypatch)

    assert _run(tmp_path, ["return-to-inbox", "entry.md", "--recheck"]) == 0

    assert str(_metadata(path)["cooldown_recheck"]) == "2"


def test_processing_edit_sets_recheck_and_return_keeps_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, notes: pathlib.Path
) -> None:
    """押さえている間に`atk wi edit --recheck`で待ちを付け、指定なしの差し戻しがその待ちを保つ。  pyfltr: allow-comment"""
    path = _write_awi_file(notes, "entry.md", body=f"要求\n\n{_PROCEDURE}")
    _start(notes, monkeypatch)

    assert _run(tmp_path, ["edit", "entry.md", "--recheck"]) == 0
    assert _metadata(path)["state"] == "processing"
    deadline = _deadline(path)

    assert _run(tmp_path, ["return-to-inbox", "entry.md"]) == 0

    metadata = _metadata(path)
    assert metadata["state"] == "inbox"
    assert _deadline(path) == deadline
    assert str(metadata["cooldown_recheck"]) == "1"
