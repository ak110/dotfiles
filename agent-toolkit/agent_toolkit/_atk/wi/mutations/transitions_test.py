import datetime
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._atk.wi.constants import BULK_SOURCE_STATES
from agent_toolkit._atk.wi.layout import entry_state_of
from agent_toolkit._atk.wi.mutations import dependencies as mutation_dependencies
from agent_toolkit._atk.wi.mutations import transitions as mutation_transitions
from agent_toolkit._testing.wi_entry_files import entry_path as _test_entry_path
from agent_toolkit._testing.wi_mutations_support import (
    _disable_convert_git,
    _disable_transition_git,
    _write_convert_awi,
    _write_convert_plan,
)
from agent_toolkit._testing.wi_mutations_transitions_support import _TERMINAL_DIRECTORIES, _place_awi, _set_state
from agent_toolkit.atk_test import _FIXED_DT, _GitCall, _make_subprocess_fake, _setup_notes, _write_awi_file


@pytest.mark.parametrize(
    ("action", "state", "target", "option"),
    [
        ("start-processing", "hold", "processing", "--user-instruction"),
        ("adopt", "hold", "adopted", "--note=終了"),
        ("reject", "hold", "rejected", "--note=終了"),
        ("reject", "inbox", "rejected", "--note=終了"),
    ],
)
def test_named_transition_with_state(action, state, target, option, tmp_path, monkeypatch):
    notes = _setup_notes(tmp_path)
    path = _place_awi(notes, "entry.md", state)
    _disable_transition_git(monkeypatch)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", action, path.name, "--state", state, option], home=tmp_path)
    assert result.value.code == 0
    assert entry_state_of(path) == target


def test_flat_awi_operations_are_public(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "entry.md")
    _disable_transition_git(monkeypatch)
    filenames = mutation_transitions.transition_entries(
        notes,
        action="start-processing",
        filenames=["entry.md"],
        now=_FIXED_DT,
    )
    assert filenames == ["entry.md"]
    assert _test_entry_path(notes, "entry.md").is_file()
    assert entry_state_of(_test_entry_path(notes, "entry.md")) == "processing"


@pytest.mark.parametrize("terminal_state", ["adopted", "rejected"])
@pytest.mark.parametrize("action", ["return-to-inbox", "hold"])
def test_agent_reopens_terminal_entry_without_old_result(
    terminal_state: str,
    action: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    source = _write_awi_file(notes, "entry.md")
    source.write_text(source.read_text(encoding="utf-8") + "\n## 処理結果\n\n- 誤った終了\n", encoding="utf-8")
    terminal = _set_state(source, terminal_state)
    monkeypatch.setenv("AI_AGENT", "1")
    _disable_transition_git(monkeypatch)

    instruction = ["--user-instruction"] if action == "hold" else []
    with pytest.raises(SystemExit) as first:
        atk.main(["wi", action, source.name, f"--state={terminal_state}", *instruction], home=tmp_path)
    assert first.value.code == 0
    destination = _test_entry_path(notes, source.name)
    assert destination.is_file()
    assert destination == source == terminal
    assert entry_state_of(destination) == ("hold" if action == "hold" else "inbox")
    assert "## 処理結果" not in destination.read_text(encoding="utf-8")

    if action == "hold":
        with pytest.raises(SystemExit) as second:
            atk.main(["wi", "unhold", source.name, "--user-instruction"], home=tmp_path)
        assert second.value.code == 0
        assert _test_entry_path(notes, source.name).is_file()
        assert entry_state_of(source) == "inbox"


@pytest.mark.parametrize("following", ["", "\n## 追記: 補足\n\n残す補足\n"])
def test_reopening_keeps_records_appended_before_the_result(
    following: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(
        notes, "entry.md", body=f"要求\n\n~~~\n<!-- atk-uwi-thread-end -->\n~~~\n\n## 処理結果\n\n- 観測の記録\n{following}"
    )
    _disable_transition_git(monkeypatch)
    before = path.read_text(encoding="utf-8")

    for argv in (["adopt", path.name, "--note=終了"], ["return-to-inbox", path.name, "--state=adopted"]):
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", *argv], home=tmp_path)
        assert exc_info.value.code == 0
        assert path.read_text(encoding="utf-8").count("## 処理結果") == 1

    assert path.read_text(encoding="utf-8").rstrip("\n") == before.rstrip("\n")


@pytest.mark.parametrize(
    ("action", "state"),
    [(action, state) for action in ("adopt", "reject") for state in BULK_SOURCE_STATES[action]],
)
def test_filename_terminal_transition_reaches_every_bulk_source_state(
    action: str,
    state: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    source = _place_awi(notes, "entry.md", state)
    _disable_transition_git(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", action, "entry.md", "--note=終了する"], home=tmp_path)

    assert exc_info.value.code == 0
    destination = _test_entry_path(notes, "entry.md")
    assert destination.is_file()
    assert source == destination
    assert entry_state_of(destination) == _TERMINAL_DIRECTORIES[action]
    assert "## 処理結果" in destination.read_text(encoding="utf-8")


@pytest.mark.parametrize("action", ["adopt", "reject"])
def test_legacy_duplicate_names_stop_before_terminal_transition(
    action: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    processing = _place_awi(notes, "entry.md", "processing", body="処理中の本文", legacy_layout=True)
    held = _place_awi(notes, "entry.md", "hold", body="保留中の本文", legacy_layout=True)
    _disable_transition_git(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", action, "entry.md"], home=tmp_path)

    assert exc_info.value.code == 2
    assert processing.is_file()
    assert held.is_file()
    assert entry_state_of(processing) == "processing"
    assert entry_state_of(held) == "hold"
    assert "処理中の本文" in processing.read_text(encoding="utf-8")
    assert "保留中の本文" in held.read_text(encoding="utf-8")


def test_reject_if_inbox_keeps_all_targets_when_hold_is_included(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    inbox_entry = _place_awi(notes, "inbox-entry.md", "inbox")
    held_entry = _place_awi(notes, "held-entry.md", "hold")
    _disable_transition_git(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "reject", "inbox-entry.md", "held-entry.md", "--if-inbox"], home=tmp_path)

    assert exc_info.value.code == 2
    assert inbox_entry.is_file()
    assert held_entry.is_file()
    assert entry_state_of(inbox_entry) == "inbox"
    assert entry_state_of(held_entry) == "hold"


def test_hold_does_not_resolve_held_entry(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    held = _place_awi(notes, "entry.md", "hold")
    _disable_transition_git(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "hold", "entry.md"], home=tmp_path)

    assert exc_info.value.code == 2
    assert held.is_file()


@pytest.mark.parametrize("state", ["processing", "inbox", "hold", "adopted", "rejected"])
@pytest.mark.parametrize("explicit_state", [False, True], ids=["implicit", "explicit"])
def test_user_can_remove_individual_entry_from_every_state(
    state: str,
    explicit_state: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    source = _write_awi_file(notes, "entry.md")
    target = _set_state(source, state)
    _disable_transition_git(monkeypatch)
    args = ["wi", "rm", source.name]
    if state == "processing":
        args.append("--force")
    if explicit_state:
        args.append(f"--state={state}")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(args, home=tmp_path)

    assert exc_info.value.code == 0
    assert not target.exists()


@pytest.mark.parametrize("state", ["inbox", "hold"])
def test_agent_can_remove_individual_entry_from_allowed_state(
    state: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    source = _write_awi_file(notes, "entry.md")
    target = _set_state(source, state)
    monkeypatch.setenv("AI_AGENT", "1")
    _disable_transition_git(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "rm", source.name], home=tmp_path)

    assert exc_info.value.code == 0
    assert not target.exists()


@pytest.mark.parametrize("state", ["adopted", "rejected"])
@pytest.mark.parametrize("explicit_state", [False, True], ids=["implicit", "explicit"])
def test_agent_rejects_individual_entry_from_forbidden_state(
    state: str,
    explicit_state: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    source = _write_awi_file(notes, "entry.md")
    target = _set_state(source, state)
    monkeypatch.setenv("AI_AGENT", "1")
    _disable_transition_git(monkeypatch)
    args = ["wi", "rm", source.name]
    if explicit_state:
        args.append(f"--state={state}")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(args, home=tmp_path)

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert f"state={state}" in err

    next_actions = [line for line in err.splitlines() if line.startswith("次の操作: ")]
    assert len(next_actions) == 1
    assert "記録として残す" in next_actions[0]
    assert "atk wi reject" in next_actions[0]
    assert target.is_file()


def test_transition_commits_fixed_path(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "entry.md")
    _disable_transition_git(monkeypatch)

    def assert_state_paths_exist(_notes: pathlib.Path, _message: str, paths: list[str], **_kwargs: object) -> None:
        assert paths == ["2026/10/entry.md"]
        assert all((_notes / path).is_file() for path in paths)

    monkeypatch.setattr(_wi_sync, "commit_and_push", assert_state_paths_exist)

    mutation_transitions.transition_entries(
        notes,
        action="start-processing",
        filenames=["entry.md"],
        now=_FIXED_DT,
    )

    assert _test_entry_path(notes, "entry.md").is_file()


@pytest.mark.parametrize(
    "dependency_args",
    [(), ("--depends-on", "replacement", "--depends-on", "replacement.md")],
)
def test_convert_to_plan_cli_rejects_removed_command_without_changes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    dependency_args: tuple[str, ...],
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_convert_awi(
        notes,
        "awi.md",
        schedule_mapping=(
            "queue_schedule:\n  dependency:\n    kind: external-user\n    condition: 回答後\n    uwi_filename: answer.md\n"
        ),
    )
    path.write_text(
        path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [predecessor.md]\n"),
        encoding="utf-8",
    )
    plan = _write_convert_plan(tmp_path, "a" * 40)
    _disable_convert_git(monkeypatch)

    with pytest.raises(SystemExit) as captured:
        atk.main(
            [
                "wi",
                "convert-to-plan",
                "awi.md",
                "--plan-file",
                str(plan),
                "--target-repo",
                "github.com/example/foo",
                *dependency_args,
            ],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert captured.value.code == 2
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["depends_on"] == ["predecessor.md"]
    assert "queue_schedule" in parsed[0]


def test_set_dependencies_uses_graph_refreshed_after_pull(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    first = _write_convert_awi(notes, "first.md")
    _write_convert_awi(notes, "second.md")
    _disable_transition_git(monkeypatch)

    def pull_with_competing_update(_path: pathlib.Path) -> None:
        first.write_text(
            first.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [second.md]\n"),
            encoding="utf-8",
        )

    monkeypatch.setattr(_wi_sync, "pull", pull_with_competing_update)

    with pytest.raises(_wi_web_input.WebInputError, match="循環"):
        mutation_dependencies.set_entry_dependencies(notes, filename="second.md", depends_on=("first.md",))


def test_cooldown_return_sets_one_utc_deadline_and_start_keeps_it(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    first = _write_awi_file(notes, "first.md")
    second = _write_awi_file(notes, "second.md")
    _disable_transition_git(monkeypatch)
    now = datetime.datetime(2024, 1, 15, 10, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=9)))
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["first.md", "second.md"], now=now)

    mutation_transitions.transition_entries(
        notes,
        action="return-to-inbox",
        filenames=["first.md", "second.md"],
        now=now,
        cooldown=mutation_transitions.Cooldown("2024-01-18T01:30:00+00:00", "公開予定日が01-18と告知されている"),
    )

    for path in (first, second):
        text = path.read_text(encoding="utf-8")
        assert "cooldown_until: '2024-01-18T01:30:00+00:00'" in text
        assert "cooldown_reason: 公開予定日が01-18と告知されている\n" in text
        assert "cooldown_recheck" not in text
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["first.md"], now=now)
    text = _test_entry_path(notes, "first.md").read_text(encoding="utf-8")
    assert "state: processing" in text
    assert "cooldown_until: '2024-01-18T01:30:00+00:00'" in text
    assert "cooldown_reason: 公開予定日が01-18と告知されている\n" in text


def _return_cli(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *extra: str) -> int:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "return-to-inbox", "first.md", *extra], home=tmp_path, now=_FIXED_DT)
    return int(exc_info.value.code or 0)


@pytest.mark.parametrize("reason", [None, "", "  "])
def test_cooldown_return_without_reason_is_rejected_before_saving(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str | None,
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "first.md")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["first.md"], now=_FIXED_DT)
    capsys.readouterr()

    extra = ["--cooldown-until", "2999-01-01T00:00:00+00:00"]
    if reason is not None:
        extra += ["--cooldown-reason", reason]
    assert _return_cli(tmp_path, monkeypatch, *extra) != 0

    err = capsys.readouterr().err
    assert "期限の時刻の根拠" in err
    assert "--recheck" in err
    assert entry_state_of(_test_entry_path(notes, "first.md")) == "processing"


@pytest.mark.parametrize(
    ("saved", "extra", "kept"),
    [
        pytest.param("known", (), True, id="known-body-only"),
        pytest.param("recheck", (), True, id="recheck-body-only"),
        pytest.param("known", ("--cooldown-until", ""), False, id="known-cleared"),
        pytest.param("recheck", ("--cooldown-until", ""), False, id="recheck-cleared"),
    ],
)
def test_return_changes_saved_wait_only_when_specified(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, saved: str, extra: tuple[str, ...], kept: bool
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "first.md", body="要求\n\n## 再確認の手順\n\n`gh release list`で確かめる\n")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["first.md"], now=_FIXED_DT)
    cooldown = (
        mutation_transitions.Cooldown("2999-01-01T00:00:00+00:00", "利用枠の回復時刻が表示されている")
        if saved == "known"
        else mutation_transitions.Cooldown(recheck=True)
    )
    mutation_transitions.transition_entries(
        notes, action="return-to-inbox", filenames=["first.md"], now=_FIXED_DT, cooldown=cooldown
    )
    before = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert before is not None
    waits = {key: before[0].get(key) for key in ("cooldown_until", "cooldown_reason", "cooldown_recheck")}
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["first.md"], now=_FIXED_DT)
    assert _return_cli(tmp_path, monkeypatch, *extra) == 0

    after = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert after is not None and after[0]["state"] == "inbox"
    current = {key: after[0].get(key) for key in ("cooldown_until", "cooldown_reason", "cooldown_recheck")}
    assert current == (waits if kept else dict.fromkeys(waits))


def test_return_rejects_clearing_together_with_recheck(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "first.md")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["first.md"], now=_FIXED_DT)
    capsys.readouterr()

    assert _return_cli(tmp_path, monkeypatch, "--cooldown-until", "", "--recheck") != 0

    assert "同時に指定できません" in capsys.readouterr().err
    assert entry_state_of(_test_entry_path(notes, "first.md")) == "processing"


@pytest.mark.parametrize("action", ["adopt", "reject"])
def test_finishing_drops_the_saved_wait(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "first.md")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["first.md"], now=_FIXED_DT)
    mutation_transitions.transition_entries(
        notes,
        action="return-to-inbox",
        filenames=["first.md"],
        now=_FIXED_DT,
        cooldown=mutation_transitions.Cooldown("2999-01-01T00:00:00+00:00", "公開予定日の告知"),
    )

    mutation_transitions.transition_entries(notes, action=action, filenames=["first.md"], now=_FIXED_DT, note="結果")

    text = _test_entry_path(notes, "first.md").read_text(encoding="utf-8")
    assert "cooldown_until" not in text and "cooldown_reason" not in text


def test_cooldown_reason_without_deadline_is_rejected(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "first.md")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["first.md"], now=_FIXED_DT)
    capsys.readouterr()

    assert _return_cli(tmp_path, monkeypatch, "--cooldown-reason", "理由だけ") != 0

    assert "--cooldown-reason" in capsys.readouterr().err
    assert entry_state_of(_test_entry_path(notes, "first.md")) == "processing"


def test_cooldown_is_rejected_for_other_actions(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "first.md")
    _disable_transition_git(monkeypatch)

    with pytest.raises(_wi_web_input.WebInputError, match="return-to-inboxでだけ"):
        mutation_transitions.transition_entries(
            notes,
            action="start-processing",
            filenames=["first.md"],
            now=_FIXED_DT,
            cooldown=mutation_transitions.Cooldown(recheck=True),
        )
    assert entry_state_of(_test_entry_path(notes, "first.md")) == "inbox"


def test_hold_does_not_record_holder(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "first.md")
    path.write_text(
        path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\nhold_record:\n  host: old\n"),
        encoding="utf-8",
    )
    _disable_transition_git(monkeypatch)

    mutation_transitions.transition_entries(notes, action="hold", filenames=["first.md"], now=_FIXED_DT)

    text = path.read_text(encoding="utf-8")
    assert entry_state_of(path) == "hold"
    assert "hold_record" not in text


def test_hold_does_not_record_processing_origin(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "processing.md")
    _disable_transition_git(monkeypatch)
    original = frontmatter_parser.parse_frontmatter(_test_entry_path(notes, "processing.md").read_text(encoding="utf-8"))

    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["processing.md"], now=_FIXED_DT)
    mutation_transitions.transition_entries(notes, action="hold", filenames=["processing.md"], now=_FIXED_DT)

    held = frontmatter_parser.parse_frontmatter(_test_entry_path(notes, "processing.md").read_text(encoding="utf-8"))
    assert original is not None and held is not None
    assert {key: value for key, value in held[0].items() if key != "hold_record"} == {**original[0], "state": "hold"}


def test_return_to_inbox_missing_file_reports_processing_state(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "return-to-inbox", "nonexistent.md"], home=tmp_path)

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "processingに存在しない" in captured.err


class TestAdoptZeroArgs:
    def test_no_args_exits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt"], home=tmp_path)

        assert exc_info.value.code == 2


class TestAdoptStampWithoutOptional:
    def test_stamp_written_with_required_only(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", "fb-001.md"], home=tmp_path)

        assert exc_info.value.code == 0
        adopted_text = _test_entry_path(notes, "fb-001.md").read_text(encoding="utf-8")
        assert "## 処理結果" in adopted_text
        assert "- 採否: adopted" in adopted_text
        assert "- 処理日時: " in adopted_text
        assert "- 対応commit作成者日時: " not in adopted_text
        assert "- 対応commit件名: " not in adopted_text
        assert "- メモ: " not in adopted_text


@pytest.mark.parametrize(
    ("action", "destination", "summary"),
    (
        ("adopt", "adopted", "成功: 1件をadoptedへ移した"),
        ("reject", "rejected", "成功: 1件をrejectedへ移した"),
    ),
)
def test_terminal_transition_prints_destination_path(
    action: str,
    destination: str,
    summary: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "entry.md")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", action, "entry.md"], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 0
    assert capsys.readouterr().out.splitlines() == [summary, str(_test_entry_path(notes, "entry.md"))]
    assert entry_state_of(_test_entry_path(notes, "entry.md")) == destination


class TestRejectIfInbox:
    def test_rejects_inbox_entry_and_preserves_note(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "inbox.md", body="保持する本文")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "reject", "inbox.md", "--if-inbox", "--note=計画作成へ移管"],
                home=tmp_path,
                now=_FIXED_DT,
            )

        assert exc_info.value.code == 0
        content = _test_entry_path(notes, "inbox.md").read_text(encoding="utf-8")
        assert "保持する本文" in content
        assert "- メモ: 計画作成へ移管" in content

    def test_processing_entry_stops_without_changes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        processing = notes / "2026" / "10"
        processing.mkdir(parents=True, exist_ok=True)
        path = processing / "processing.md"
        path.write_text(
            "---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: processing\n---\n\n処理中本文\n",
            encoding="utf-8",
        )
        original = path.read_text(encoding="utf-8")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "reject", "processing.md", "--if-inbox"], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 2
        assert path.read_text(encoding="utf-8") == original
        assert entry_state_of(_test_entry_path(notes, "processing.md")) == "processing"
        assert not any("commit" in call["cmd"] for call in git_calls)

    def test_mixed_states_stop_the_whole_batch(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        inbox = _write_awi_file(notes, "inbox.md", body="inbox本文")
        processing_dir = notes / "2026" / "10"
        processing_dir.mkdir(parents=True, exist_ok=True)
        processing = processing_dir / "processing.md"
        processing.write_text(
            "---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: processing\n---\n\nprocessing本文\n",
            encoding="utf-8",
        )
        inbox_original = inbox.read_text(encoding="utf-8")
        processing_original = processing.read_text(encoding="utf-8")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "reject", "inbox.md", "processing.md", "--if-inbox"],
                home=tmp_path,
                now=_FIXED_DT,
            )

        assert exc_info.value.code == 2
        assert inbox.read_text(encoding="utf-8") == inbox_original
        assert processing.read_text(encoding="utf-8") == processing_original
        assert entry_state_of(inbox) == "inbox"
        assert entry_state_of(processing) == "processing"
        assert not any("commit" in call["cmd"] for call in git_calls)


def test_reopening_removes_whole_multiline_note(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "entry.md", body="要求\n")
    _disable_transition_git(monkeypatch)
    before = path.read_text(encoding="utf-8")
    note = "終了\n\n## 確認したこと\n\n- 項目\n\n```text\n## 引用\n```"

    for argv in (["adopt", path.name, f"--note={note}"], ["return-to-inbox", path.name, "--state=adopted"]):
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", *argv], home=tmp_path)
        assert exc_info.value.code == 0

    assert path.read_text(encoding="utf-8").rstrip("\n") == before.rstrip("\n")
