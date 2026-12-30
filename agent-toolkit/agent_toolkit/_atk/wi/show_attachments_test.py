import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi.batch import parse_show_batch
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import display_time
from agent_toolkit._common import wi_show_attachments as show_attachments
from agent_toolkit._plan import wi_originals
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit.atk_test import _setup_notes, _write_awi_file

_NAME = "20261125-101303-001.md"
_STEM = _NAME.removesuffix(".md")
_AUTHORED_TAIL = f"{show_attachments.LIST_HEADING}\n添付: log.txt (attachments/{_STEM}/log.txt)"
_FENCED_EXAMPLE = f"例:\n\n```text\n### {_NAME} [inbox] attachments=1\n{_AUTHORED_TAIL}\n```\n\n後続の本文"


@pytest.fixture(autouse=True)
def _git_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


def _show(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    with pytest.raises(SystemExit) as exited:
        atk.main(["wi", "show", "--skip-pull", *args], home=tmp_path)
    assert exited.value.code == 0
    return capsys.readouterr().out


def _attach(notes: pathlib.Path, *names: str) -> None:
    folder = notes / "attachments" / _STEM
    folder.mkdir(parents=True)
    for name in names:
        (folder / name).write_bytes(b"x")


@pytest.mark.parametrize("attached", [(), ("log.txt",), ("a.png", "log.txt")], ids=["none", "one", "two"])
@pytest.mark.parametrize(
    "body",
    ["# 本文", f"# 本文\n\n{_AUTHORED_TAIL}", f"# 本文\n\n{_FENCED_EXAMPLE}"],
    ids=["plain", "authored-same-tail", "fenced-example"],
)
@pytest.mark.parametrize("listing", [False, True], ids=["named", "all"])
def test_show_output_round_trips_to_the_stored_body(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], attached: tuple[str, ...], body: str, listing: bool
) -> None:
    notes = _setup_notes(tmp_path)
    stored = _write_awi_file(notes, _NAME, body=body).read_text(encoding="utf-8")
    if attached:
        _attach(notes, *attached)

    out = _show(tmp_path, capsys, *(["--all"] if listing else [_NAME]))

    for name in attached:
        assert f"添付: {name} ({(notes / 'attachments' / _STEM / name).as_posix()})" in out.splitlines()
    assert (f" attachments={len(attached)}" in out) is bool(attached)
    entries = parse_show_batch(out)
    assert [entry.raw_text for entry in entries] == [stored]
    if not listing:
        assert wi_originals.normalize_wi_original(out, _NAME) == stored


def test_target_branch_label_is_an_entry_heading(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _setup_notes(tmp_path)
    stored = _write_awi_file(notes, _NAME, body="# 本文").read_text(encoding="utf-8")
    stored = stored.replace("type: awi\n", "type: awi\ntarget_branch: develop\n")
    (next(notes.rglob(_NAME))).write_text(stored, encoding="utf-8")
    _attach(notes, "log.txt")

    out = _show(tmp_path, capsys, _NAME)

    assert f"### {_NAME} [inbox] target_branch=develop attachments=1" in out.splitlines()
    assert [entry.raw_text for entry in parse_show_batch(out)] == [stored]
    assert wi_originals.normalize_wi_original(out, _NAME) == stored


@pytest.mark.parametrize(
    "tail",
    [
        "添付: log.txt (attachments/x/log.txt)",
        f"{show_attachments.LIST_HEADING}\n本文の行",
        f"本文の行\n{show_attachments.LIST_HEADING}",
    ],
    ids=["missing-heading", "line-shape", "count-short"],
)
def test_declared_count_mismatch_is_rejected_without_trimming(tail: str) -> None:
    text = f"### {_NAME} [inbox] attachments=2\n---\ntype: awi\ntarget_repo: github.com/example/foo\n---\n\n# 本文\n\n{tail}\n"

    with pytest.raises(WebInputError, match="添付の件数"):
        parse_show_batch(text)
    with pytest.raises(ValueError, match="添付の件数"):
        wi_originals.normalize_wi_original(f"## target_repo: github.com/example/foo\n{text}", _NAME)


def test_old_output_without_count_keeps_attachment_lines_in_the_body() -> None:
    line = f"添付: a.png (attachments/{_STEM}/a.png)"
    text = f"### {_NAME} [inbox]\n---\ntype: awi\ntarget_repo: github.com/example/foo\n---\n\n# 本文\n{line}\n"

    assert parse_show_batch(text)[0].body.endswith(f"{line}\n")


@pytest.mark.parametrize("selection", [(_NAME,), ("--all",)])
@pytest.mark.parametrize("count", [1, 2])
def test_show_history_is_separate_from_the_original(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], selection: tuple[str], count: int
) -> None:
    notes = _setup_notes(tmp_path)
    stored = _write_awi_file(notes, _NAME, body="# 現在の本文").read_text(encoding="utf-8")
    _attach(notes, "history.md", "log.txt")
    history = "".join(f"<!-- atk:history:2026-12-12T08:00:0{i}+00:00 -->\n## 追記: 過去の記録{i}\n" for i in range(count))
    (notes / "attachments" / _STEM / "history.md").write_text(history, encoding="utf-8")

    out = _show(tmp_path, capsys, *selection)
    old_notice = f"経緯: {count}件（--historyで表示）"
    if selection == (_NAME,):
        assert out.rstrip().endswith(f"経緯: {count}件（--historyで表示。--fullとは別に実行）")
        full = _show(tmp_path, capsys, _NAME, "--full")
        assert full.rstrip().endswith(old_notice)
        assert parse_show_batch(full)[0].raw_text == stored
    else:
        assert out.rstrip().endswith(old_notice)
    assert "過去の記録" not in out
    assert parse_show_batch(out)[0].raw_text == stored
    if selection == (_NAME,):
        assert wi_originals.normalize_wi_original(out, _NAME) == stored
    expanded = _show(tmp_path, capsys, *selection, "--history")
    assert (
        expanded.index("現在の本文")
        < expanded.index(display_time.format_display_iso("2026-12-12T08:00:00+00:00", seconds=True))
        < expanded.index("## 追記: 過去の記録0")
    )
    assert expanded.count("過去の記録") == count
    assert "（--historyで表示" not in expanded


def test_show_leaves_unrelated_history_attachment_alone(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, _NAME, body="# 本文")
    _attach(notes, "history.md")
    out = _show(tmp_path, capsys, _NAME)
    assert "添付: history.md" in out
    assert "経緯:" not in out
    assert _show(tmp_path, capsys, _NAME, "--history") == out


def test_show_tells_skipped_items_apart_from_the_body(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    notes = _setup_notes(tmp_path)
    stored = _write_awi_file(notes, _NAME, body="# 本文").read_text(encoding="utf-8")
    _attach(notes, "log.txt")
    (notes / "attachments" / _STEM / "__pycache__").mkdir()

    with pytest.raises(SystemExit) as exited:
        atk.main(["wi", "show", "--skip-pull", _NAME], home=tmp_path)
    shown = capsys.readouterr()

    assert exited.value.code == 0
    assert parse_show_batch(shown.out)[0].raw_text == stored
    assert "添付: log.txt" in shown.out
    assert [line for line in shown.err.splitlines() if "__pycache__" in line] == [
        f"情報: {_NAME}の添付のディレクトリにある、添付でないものは表示しない: __pycache__"
    ]
