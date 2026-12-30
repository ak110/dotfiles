import datetime
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import attachments, frontmatter, readiness
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._atk.wi.entry_index import EntryIndex
from agent_toolkit._atk.wi.mutations import release_check
from agent_toolkit._common import markdown_headings
from agent_toolkit._testing.atk_support import _make_subprocess_fake, _setup_notes, _write_awi_file

_NOW = datetime.datetime(2026, 12, 23, 14, 0, 0)
_NEW = "20261223-140000-001.md"
_NEXT = "20261223-140000-002.md"
_DUE = "2099-01-06T09:00:00+09:00"
_PROCEDURE = "- 条件: 「更新が警告なく終わる」（完成条件2）\n- 見る場所: 更新のログ\n- 不合格: 警告が1行でもある"


@pytest.fixture(name="notes")
def fixture_notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    notes = _setup_notes(tmp_path)
    _entry(
        notes,
        "entry.md",
        "# 更新が警告なく終わる\n\n## 完成条件\n\n2. 更新が警告なく終わる\n\n## ユーザー発言の逐語引用\n\n> 警告を出さないで\n",
        source="add-awi-by-user",
        kind="bug",
        merge_branch="handoff/lane-01",
    )
    return notes


def _entry(notes: pathlib.Path, name: str, body: str, **extra: object) -> pathlib.Path:
    path = _write_awi_file(notes, name, body=body)
    data, text = _read(path)
    path.write_text(frontmatter.serialize_frontmatter({**data, **extra}, text), encoding="utf-8")
    return path


def _read(path: pathlib.Path) -> tuple[dict[str, object], str]:
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    return parsed


def _find(notes: pathlib.Path, name: str) -> pathlib.Path:
    (path,) = notes.rglob(name)
    return path


def _run(tmp_path: pathlib.Path, *argv: str) -> int:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", *argv], home=tmp_path, now=_NOW)
    return int(result.value.code or 0)


def _split(tmp_path: pathlib.Path, *, name: str = "entry.md", procedure: str = _PROCEDURE, at: str = _DUE) -> int:
    draft = tmp_path / "check.md"
    draft.write_text(procedure, encoding="utf-8")
    return _run(tmp_path, "check-after-release", name, "--body-file", str(draft), "--at", at)


def test_adoption_leaves_the_unchecked_condition_in_a_dated_entry(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _split(tmp_path) == 0
    assert _run(tmp_path, "adopt", "entry.md", "--note", "実装と試験を確かめた") == 0

    original, body = _read(_find(notes, "entry.md"))
    result = body[body.index("## 処理結果") :]
    assert original["state"] == "adopted" and "未確認で残る" in result and _NEW in result and "実装と試験を確かめた" in result
    assert original["source"] == "add-awi-by-user"
    assert original["merge_branch"] == "handoff/lane-01"

    created, text = _read(_find(notes, _NEW))
    assert {key: created.get(key) for key in ("state", "observes", "source", "kind", "cooldown_until", "merge_branch")} == {
        "state": "inbox",
        "observes": "entry.md",
        "source": "check-after-release",
        "kind": "bug",
        "cooldown_until": _DUE,
        "merge_branch": None,
    }
    assert _PROCEDURE in text and "## ユーザー発言の逐語引用\n\n> 警告を出さないで" in text
    assert readiness.calculate_readiness(notes, None).blocked_reasons[_NEW] == "cooldown-until"
    assert not frontmatter.counted_adoptions({_NEW: created}, {})


@pytest.mark.parametrize(("original", "check"), [("high", None), ("low", "low")])
def test_check_is_not_urgent_because_the_original_was(
    notes: pathlib.Path, tmp_path: pathlib.Path, original: str, check: str | None
) -> None:
    _entry(notes, "entry.md", "# 更新が警告なく終わる", priority=original)
    assert _split(tmp_path) == 0
    assert _read(_find(notes, _NEW))[0].get("priority") == check


def test_failed_check_becomes_an_ordinary_entry_to_fix(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _split(tmp_path) == 0
    _, text = _read(_find(notes, _NEW))
    draft = tmp_path / "fix.md"
    for key, code in (("observes: other.md", 1), ('observes: ""', 0)):
        draft.write_text(f"---\n{key}\n---\n{text}\n### 結果\n\n警告が2行ある\n", encoding="utf-8")
        assert bool(_run(tmp_path, "edit", _NEW, "--body-file", str(draft))) == bool(code)
        assert ("observes" in _read(_find(notes, _NEW))[0]) == bool(code)


def test_follower_waiting_for_the_result_keeps_waiting(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    waiting = {"depends_on": ["entry.md"], "cooldown_until": "2000-01-01T00:00:00+00:00", "cooldown_recheck": "1"}
    _entry(notes, "result.md", "## 再確認の手順\n\n結果を見る", **waiting)
    _entry(notes, "code.md", "本文", depends_on=["entry.md"])
    assert _split(tmp_path) == 0
    assert _run(tmp_path, "adopt", "entry.md") == 0

    assert _read(_find(notes, "result.md"))[0]["depends_on"] == ["entry.md", _NEW]
    assert _read(_find(notes, "code.md"))[0]["depends_on"] == ["entry.md"]
    assert "code.md" in readiness.calculate_readiness(notes, None).ready
    assert "result.md" not in readiness.calculate_readiness(notes, None).ready


def _is_ready(notes: pathlib.Path, name: str) -> bool:
    direct = readiness.calculate_readiness(notes, None)
    indexed, warnings = EntryIndex(notes).scan(WI_STATES)
    assert not warnings
    assert readiness.calculate_readiness(notes, None, snapshot=readiness.snapshot_from_index(indexed)) == direct
    return name in direct.ready


@pytest.mark.parametrize("added", ["before the split", "after the split", "after the adoption"])
def test_follower_waits_for_the_check_whenever_it_was_added(notes: pathlib.Path, tmp_path: pathlib.Path, added: str) -> None:
    steps = {
        "after the split": lambda: _split(tmp_path, at="2000-01-01T00:00:00+00:00"),
        "after the adoption": lambda: _run(tmp_path, "adopt", "entry.md"),
    }
    for moment in ("before the split", *steps):
        assert steps.get(moment, lambda: 0)() == 0
        if moment == added:
            waiting = {"depends_on": ["entry.md"], "cooldown_until": "2000-01-01T00:00:00+00:00", "cooldown_recheck": "1"}
            _entry(notes, "result.md", "## 再確認の手順\n\n結果を見る", **waiting)
            _entry(notes, "code.md", "本文", depends_on=["entry.md"])
    assert _is_ready(notes, "code.md") and not _is_ready(notes, "result.md")
    draft = tmp_path / "fix.md"
    draft.write_text(f'---\nobserves: ""\n---\n{_read(_find(notes, _NEW))[1]}\n### 結果\n\n警告が2行ある\n', encoding="utf-8")
    assert _run(tmp_path, "edit", _NEW, "--body-file", str(draft)) == 0
    assert _split(tmp_path, name=_NEW) == 0
    assert _run(tmp_path, "adopt", _NEW) == 0
    assert not _is_ready(notes, "result.md")
    assert _run(tmp_path, "adopt", _NEXT) == 0
    assert _is_ready(notes, "result.md")


def test_check_postponed_without_a_known_time_does_not_wait_for_itself(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _split(tmp_path) == 0
    assert _run(tmp_path, "adopt", "entry.md") == 0
    path = _find(notes, _NEW)
    data, text = _read(path)
    data |= {"cooldown_until": "2000-01-01T00:00:00+00:00", "cooldown_recheck": "1"}
    path.write_text(frontmatter.serialize_frontmatter(data, text), encoding="utf-8")
    assert _is_ready(notes, _NEW)


@pytest.mark.parametrize("closing", ["adopt", "reject", "rm"])
def test_reopened_entry_gets_a_new_check_after_the_old_one_ended(
    notes: pathlib.Path, tmp_path: pathlib.Path, closing: str
) -> None:
    assert _split(tmp_path) == 0
    assert _run(tmp_path, "adopt", "entry.md") == 0
    assert _run(tmp_path, closing, _NEW) == 0
    assert _run(tmp_path, "return-to-inbox", "entry.md", "--state", "adopted") == 0
    assert _run(tmp_path, "adopt", "entry.md") == 0
    assert f"`{_NEW}`で確かめる" not in _read(_find(notes, "entry.md"))[1]
    assert _run(tmp_path, "return-to-inbox", "entry.md", "--state", "adopted") == 0

    assert _split(tmp_path) == 0
    created = str(_read(_find(notes, "entry.md"))[0]["observed_by"])
    assert _read(_find(notes, created))[0]["state"] == "inbox"
    assert _run(tmp_path, "adopt", "entry.md") == 0
    assert f"`{created}`で確かめる" in _read(_find(notes, "entry.md"))[1]


def test_retry_after_an_unfinished_save_points_to_the_save(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _split(tmp_path) == 0
    for dirty in (False, True):
        monkeypatch.setattr(release_check.git_sync, "is_worktree_dirty", lambda _notes, dirty=dirty: dirty)
        capsys.readouterr()
        assert _split(tmp_path) != 0
        assert ("atk wi commit" in capsys.readouterr().err) == dirty
    assert len(list(notes.rglob("20261223-*.md"))) == 1


@pytest.mark.parametrize(("procedure", "at"), [("  \n", _DUE), (_PROCEDURE, "2099-01-06T09:00:00")])
def test_unusable_input_saves_nothing(notes: pathlib.Path, tmp_path: pathlib.Path, procedure: str, at: str) -> None:
    before = {path: path.read_bytes() for path in notes.rglob("*.md")}
    assert _split(tmp_path, procedure=procedure, at=at) != 0
    assert {path: path.read_bytes() for path in notes.rglob("*.md")} == before


def test_condition_is_split_once(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _split(tmp_path) == 0
    before = {path: path.read_bytes() for path in notes.rglob("*.md")}
    assert _split(tmp_path) != 0
    assert _split(tmp_path, name=_NEW) != 0
    assert {path: path.read_bytes() for path in notes.rglob("*.md")} == before


def test_check_waits_for_the_adoption(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _split(tmp_path, at="2000-01-01T00:00:00+00:00") == 0
    assert _NEW not in readiness.calculate_readiness(notes, None).ready
    assert _run(tmp_path, "adopt", "entry.md") == 0
    assert _NEW in readiness.calculate_readiness(notes, None).ready


def test_unknown_branch_is_refused_and_a_known_one_is_saved(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = str(_read(_find(notes, "entry.md"))[0]["target_repo"])
    monkeypatch.setattr(release_check.config_settings, "repository_settings", lambda **_: {repo: {"path": str(tmp_path)}})
    monkeypatch.setattr(release_check.release_wait, "base_known", lambda _tree, branch: branch == "master")
    draft = tmp_path / "check.md"
    draft.write_text(_PROCEDURE, encoding="utf-8")
    command = ("check-after-release", "entry.md", "--body-file", str(draft), "--at", _DUE, "--branch")
    assert _run(tmp_path, *command, "mster") != 0
    assert not list(notes.rglob(_NEW))
    assert _run(tmp_path, *command, "master") == 0
    assert _read(_find(notes, _NEW))[0]["observes_branch"] == "master"


def test_headings_in_the_procedure_stay_inside_its_section(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    _entry(notes, "plain.md", "## 完成条件\n\n更新が終わる", kind="bug")
    _entry(notes, "headed.md", "## 完成条件\n\n更新が終わる", kind="bug")
    fence = "```md\n## 例\n```"
    headed = f"## 条件\n\n終わる\n\n### 見る場所\n\n{fence}\n\n操作\n---\n\n更新する"
    assert _split(tmp_path, name="plain.md") == 0
    assert _split(tmp_path, name="headed.md", procedure=headed) == 0

    plain, nested = (_read(_find(notes, name))[1] for name in (_NEW, _NEXT))
    names = [name for name, _ in markdown_headings.h2_sections(plain)]
    assert [name for name, _ in markdown_headings.h2_sections(nested)] == names
    section = "\n".join(markdown_headings.last_h2_section_lines(nested, "再確認の手順") or [])
    assert section.strip() == f"### 条件\n\n終わる\n\n#### 見る場所\n\n{fence}\n\n### 操作\n\n更新する"


def test_quoted_attachments_are_copied_to_the_check(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "# 画面\n\nattachment:unquoted.png\n\n## ユーザー発言の逐語引用\n\n> 直して\n\n添付: attachment:screen.png\n"
    path = _entry(notes, "shown.md", body)
    before = path.read_bytes()
    assert _split(tmp_path, name="shown.md") == 1
    assert "screen.png" in capsys.readouterr().err
    assert path.read_bytes() == before and not list(notes.rglob(_NEW))

    folder = notes / "attachments" / "shown"
    folder.mkdir(parents=True)
    for name in ("screen.png", "unquoted.png"):
        (folder / name).write_bytes(name.encode())
    (tmp_path / "steps.txt").write_text("手順", encoding="utf-8")
    assert _split(tmp_path, name="shown.md", procedure="- 手順: attachment:steps.txt\n- 不合格: 残る") == 0
    saved = {item.name: item.read_bytes() for item in attachments.paths(notes, _NEW)}
    assert saved == {"screen.png": b"screen.png", "steps.txt": "手順".encode()}


def test_refused_attachment_leaves_the_waiting_entry_unchanged(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = {"depends_on": ["entry.md"], "cooldown_until": "2000-01-01T00:00:00+00:00", "cooldown_recheck": "1"}
    follower = _entry(notes, "follower.md", "# 続き\n", **waiting)
    before = follower.read_bytes()
    (tmp_path / "steps.txt").write_text("手順", encoding="utf-8")
    procedure = "- 手順: attachment:steps.txt\n- 不合格: 残る"
    with monkeypatch.context() as patch:
        patch.setattr(attachments, "_stored", lambda folder: 10**12 if folder.is_relative_to(notes) else 0)
        assert _split(tmp_path, procedure=procedure) == 1
    assert follower.read_bytes() == before and not list(notes.rglob(_NEW))
    assert _split(tmp_path, procedure=procedure) == 0
    assert _NEW in follower.read_text(encoding="utf-8")
