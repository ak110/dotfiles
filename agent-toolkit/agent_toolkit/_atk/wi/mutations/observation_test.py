import datetime
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import deferred_merge, observation_record, partial_record
from agent_toolkit._testing.atk_support import _make_subprocess_fake, _setup_notes, _write_awi_file

_COMMIT, _PUBLIC = "a" * 40, "b" * 40
_FIRST = ("--commit", _COMMIT, "--earliest", "unknown", "--deadline", "2099-01-01T00:00+09:00", "--plan", "計画なし")
_REFLECTED = ("--reflected-at", "2026-12-08T10:00+09:00", "--reflected-result", "公開の記録")


@pytest.fixture(name="path")
def fixture_path(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    return _write_awi_file(notes, "entry.md", body="# 件名\n\n要求")


def _record(tmp_path: pathlib.Path, *options: str, remaining: str | None = "残りを確かめる") -> int:
    if remaining is not None:
        draft = tmp_path / "remaining.md"
        draft.write_text(remaining, encoding="utf-8")
        options = (*options, "--remaining-file", str(draft))
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "record-observation", "entry.md", *options], home=tmp_path)
    assert isinstance(result.value.code, int)
    return result.value.code


def _saved(path: pathlib.Path) -> observation_record.Observation:
    value = observation_record.read(path.read_text(encoding="utf-8"))
    assert value is not None
    return value


def test_later_records_keep_the_values_that_were_not_given(path: pathlib.Path, tmp_path: pathlib.Path) -> None:
    remaining = "1つ目の条件\n\n## 見出しに見える行\n- 再開区分: 再実装へ戻す"
    assert _record(tmp_path, *_FIRST, remaining=remaining) == 0
    assert _record(tmp_path, "--reflected-head", _PUBLIC, *_REFLECTED, "--no-wait", remaining=None) == 0
    value = _saved(path)
    assert (value.commit, value.remaining, value.earliest, value.deadline, value.plan, value.waiting) == (
        _COMMIT,
        remaining,
        None,
        "2099-01-01T00:00:00+09:00",
        "計画なし",
        "none",
    )
    assert value.recorded_at is not None and datetime.datetime.fromisoformat(value.recorded_at).tzinfo is not None
    assert value.reflection == observation_record.Reflection(_PUBLIC, "2026-12-08T10:00+09:00", "公開の記録")
    text = path.read_text(encoding="utf-8")
    assert text.count("\n## 反映後の観測の再開記録\n") == 1 and "\n- 観測待機: なし\n" in text

    # 新しい実装の観測では、前の実装の反映を使わない。  pyfltr: allow-comment
    assert _record(tmp_path, "--commit", "c" * 40, remaining=None) == 0
    assert (_saved(path).reflection, _saved(path).waiting) == (None, None)


def test_returning_to_implementation_drops_the_observation_schedule(path: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _record(tmp_path, *_FIRST) == 0
    assert _record(tmp_path, "--resume", "reimplement", remaining=None) == 1
    assert deferred_merge.observed_commit(path.read_text(encoding="utf-8")) == _COMMIT
    assert _record(tmp_path, "--resume", "reimplement", remaining="未達の内容") == 0
    value = _saved(path)
    assert (value.observing, value.deadline, value.commit, value.remaining) == (False, None, _COMMIT, "未達の内容")
    assert deferred_merge.observed_commit(path.read_text(encoding="utf-8")) is None

    # 再実装した後は、手順書の例のまま観測へ戻せる。  pyfltr: allow-comment
    again = ("--commit", _PUBLIC, *_FIRST[2:])
    assert _record(tmp_path, *again) == 0
    assert deferred_merge.observed_commit(path.read_text(encoding="utf-8")) == _PUBLIC


def test_judgment_ignores_changes_to_the_displayed_text(path: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _record(tmp_path, *_FIRST) == 0
    text = path.read_text(encoding="utf-8")
    head, body = text.rsplit("\n---\n", 1)
    for changed in (
        body.replace("## 反映後の観測の再開記録", "## 別の名前"),
        body.replace("- 実装commit", "- commit"),
        "\n本文\n",
    ):
        assert deferred_merge.observed_commit(f"{head}\n---\n{changed}") == _COMMIT
    assert deferred_merge.observed_commit(body) is None


@pytest.mark.parametrize(
    ("options", "missing"),
    [
        (("--commit", _COMMIT), "--earliest・--deadline・--plan"),
        ((*_FIRST, "--commit", "a" * 12), "完全OID"),
        ((*_FIRST, "--deadline", "2099-01-01T00:00"), "--deadline"),
        ((*_FIRST, "--reflected-head", _PUBLIC), "3つとも"),
        ((*_FIRST, "--reflected-head", "b" * 12, *_REFLECTED), "公開HEAD"),
        (("--resume", "reimplement", *_FIRST), "再実装へ戻す"),
    ],
)
def test_invalid_values_are_rejected_without_saving(
    path: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], options: tuple[str, ...], missing: str
) -> None:
    before = path.read_bytes()
    assert _record(tmp_path, *options) == 1
    assert missing in capsys.readouterr().err
    assert path.read_bytes() == before


def test_append_leads_to_the_command_instead_of_saving_text_only(
    path: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = path.read_bytes()
    draft = tmp_path / "append.md"
    draft.write_text("## 反映後の観測の再開記録（補足）\n\n- 再開区分: 反映後の観測だけが残る\n", encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "edit", path.name, "--append", "--body-file", str(draft)], home=tmp_path)
    assert result.value.code == 1 and f"atk wi record-observation {path.name}" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_partial_record_written_after_the_observation_is_newer(path: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path.write_text(path.read_text(encoding="utf-8") + "\n" + partial_record.body(_PUBLIC), encoding="utf-8")
    assert _record(tmp_path, *_FIRST) == 0
    text = path.read_text(encoding="utf-8")
    assert not partial_record.follows_observation(text)
    assert partial_record.follows_observation(f"{text}\n{partial_record.body(_COMMIT)}")
