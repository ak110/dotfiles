import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY, AGENT_AWI_SECTIONS
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args
from agent_toolkit._testing.wi_mutations_support import _write_uwi_entry
from agent_toolkit._testing.wi_mutations_transitions_support import _set_agent_environment
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes, _write_awi_file

_NOTICE = "情報: 要件を変えうる保存"
_REQUIREMENT_APPEND = "## 追記: 完成条件に一覧の並び順を加える\n\n一覧は更新日の降順に並べる\n"
_RECORD_APPEND = "## 処理結果\n\n- 途中まで確かめた\n"
_REPLACEMENT = f"# 改めた要求\n\n本文\n\n{AGENT_AWI_SECTIONS}\n"
_MERGE_UPDATE = f"---\ntype: awi\nmerge_branch: feat/example\n---\n\n{AGENT_AWI_BODY}\n"


@pytest.fixture(name="notes")
def fixture_notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    _set_agent_environment(monkeypatch, agent=True)
    return _setup_notes(tmp_path)


def _edit(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], argv: list[str]) -> str:
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)
    captured = capsys.readouterr()
    assert (exc_info.value.code or 0) == 0, captured.err
    return captured.out


@pytest.mark.parametrize("dry_run", [False, True], ids=["save", "dry-run"])
@pytest.mark.parametrize(
    ("message", "append"),
    [pytest.param(_REQUIREMENT_APPEND, True, id="requirement-append"), pytest.param(_REPLACEMENT, False, id="replace")],
)
def test_agent_requirement_change_to_awi_prints_review_notice(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    notes: pathlib.Path,
    message: str,
    append: bool,
    dry_run: bool,
) -> None:
    path = _write_awi_file(notes, "entry.md", body="元の要求")
    argv = [*_edit_body_args(tmp_path, path.name, message, append=append), *(["--dry-run"] if dry_run else [])]

    out = _edit(tmp_path, capsys, argv)

    notices = [line for line in out.splitlines() if line.startswith(_NOTICE)]
    assert len(notices) == 1
    assert path.name in notices[0]
    assert ("## 追記: 完成条件に一覧の並び順を加える" in notices[0]) == append


def test_record_append_does_not_print_review_notice(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], notes: pathlib.Path
) -> None:
    path = _write_awi_file(notes, "entry.md", body="元の要求")

    out = _edit(tmp_path, capsys, _edit_body_args(tmp_path, path.name, _RECORD_APPEND, append=True))

    assert _NOTICE not in out


def test_merge_update_does_not_print_review_notice(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], notes: pathlib.Path
) -> None:
    path = _write_awi_file(notes, "entry.md", body="元の要求")

    out = _edit(tmp_path, capsys, _edit_body_args(tmp_path, path.name, _MERGE_UPDATE))

    assert "merge_branch: feat/example" in path.read_text(encoding="utf-8")
    assert _NOTICE not in out


@pytest.mark.parametrize("dry_run", [False, True], ids=["save", "dry-run"])
def test_only_replacing_a_detailed_awi_with_detail_prints_review_notice(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], notes: pathlib.Path, dry_run: bool
) -> None:
    path = _write_awi_file(notes, "entry.md", body="元の要求")
    path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")

    out = _edit(tmp_path, capsys, [*_edit_body_args(tmp_path, path.name, _REPLACEMENT), "--detail"])

    assert "detailed: true" in path.read_text(encoding="utf-8")
    assert _NOTICE not in out

    revised = _REPLACEMENT.replace("改めた要求", "さらに改めた要求")
    argv = [*_edit_body_args(tmp_path, path.name, revised), "--detail", *(["--dry-run"] if dry_run else [])]
    out = _edit(tmp_path, capsys, argv)

    assert [path.name in line for line in out.splitlines() if line.startswith(_NOTICE)] == [True], out


def test_uwi_replacement_does_not_print_review_notice(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], notes: pathlib.Path
) -> None:
    path = _write_uwi_entry(notes, "question.md")

    out = _edit(tmp_path, capsys, _edit_body_args(tmp_path, path.name, "変更後の質問"))

    assert "変更後の質問" in path.read_text(encoding="utf-8")
    assert _NOTICE not in out


@pytest.mark.parametrize(
    ("message", "append"),
    [pytest.param(_REQUIREMENT_APPEND, True, id="requirement-append"), pytest.param(_REPLACEMENT, False, id="replace")],
)
def test_human_requirement_change_does_not_print_review_notice(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    notes: pathlib.Path,
    message: str,
    append: bool,
) -> None:
    _set_agent_environment(monkeypatch, agent=False)
    path = _write_awi_file(notes, "entry.md", body="元の要求")

    out = _edit(tmp_path, capsys, _edit_body_args(tmp_path, path.name, message, append=append))

    assert _NOTICE not in out
