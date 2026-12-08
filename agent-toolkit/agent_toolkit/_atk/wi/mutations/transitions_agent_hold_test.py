import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._atk.wi.layout import entry_state_of
from agent_toolkit._atk.wi.mutations import transitions as mutation_transitions
from agent_toolkit._testing.wi_add_support import _patch_cmd_add_operations
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit._testing.wi_entry_files import entry_path as _test_entry_path
from agent_toolkit._testing.wi_mutations_support import _disable_transition_git
from agent_toolkit._testing.wi_mutations_transitions_support import _set_agent_environment, _set_state
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file

_ALTERNATIVES = ("`atk wi start-processing`", "`atk wi set-dependencies`", "`--cooldown-until`", "`--recheck`")

_OPERATIONS = [
    pytest.param(["hold"], "inbox", "hold", id="hold"),
    pytest.param(["unhold"], "hold", "inbox", id="unhold"),
]


def _transition(tmp_path: pathlib.Path, argv: list[str], *extra: str) -> int:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", *argv, "entry.md", *extra], home=tmp_path, now=_FIXED_DT)
    return int(exc_info.value.code or 0)


@pytest.mark.parametrize(("argv", "source", "destination"), _OPERATIONS)
def test_agent_hold_operation_without_user_instruction_is_rejected_with_alternatives(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    source: str,
    destination: str,
) -> None:
    del destination
    notes = _setup_notes(tmp_path)
    path = _set_state(_write_awi_file(notes, "entry.md"), source)
    original = path.read_bytes()
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    _set_agent_environment(monkeypatch, agent=True)

    assert _transition(tmp_path, argv) != 0

    assert path.read_bytes() == original
    err = capsys.readouterr().err
    assert "失敗: " in err
    assert "`--user-instruction`" in err
    for alternative in _ALTERNATIVES:
        assert alternative in err


@pytest.mark.parametrize(("argv", "source", "destination"), _OPERATIONS)
@pytest.mark.parametrize("agent", [True, False], ids=["agent-with-instruction", "human"])
def test_hold_operation_succeeds_with_user_instruction_or_for_humans(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    source: str,
    destination: str,
    agent: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _set_state(_write_awi_file(notes, "entry.md"), source)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    _set_agent_environment(monkeypatch, agent=agent)

    assert _transition(tmp_path, argv, *(["--user-instruction"] if agent else [])) == 0

    assert entry_state_of(_test_entry_path(notes, "entry.md")) == destination


def test_agent_start_processing_from_hold_requires_user_instruction(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _setup_notes(tmp_path)
    path = _set_state(_write_awi_file(notes, "entry.md"), "hold")
    original = path.read_bytes()
    _disable_transition_git(monkeypatch)
    _set_agent_environment(monkeypatch, agent=True)

    with pytest.raises(_wi_web_input.WebInputError) as raised:
        mutation_transitions.transition_entries(
            notes, action="start-processing", filenames=["entry.md"], now=_FIXED_DT, state="hold", actor_is_agent=True
        )
    assert path.read_bytes() == original
    for alternative in _ALTERNATIVES:
        assert alternative in (raised.value.next_action or "")

    mutation_transitions.transition_entries(
        notes,
        action="start-processing",
        filenames=["entry.md"],
        now=_FIXED_DT,
        state="hold",
        actor_is_agent=True,
        user_instruction=True,
    )
    assert entry_state_of(path) == "processing"


@pytest.mark.parametrize(("agent", "extra"), [(False, ()), (True, ("--user-instruction",))], ids=["human", "agent-instructed"])
def test_bulk_start_processing_takes_hold_entries(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, agent: bool, extra: tuple[str, ...]
) -> None:
    notes = _setup_notes(tmp_path)
    path = _set_state(_write_awi_file(notes, "entry.md"), "hold")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    _set_agent_environment(monkeypatch, agent=agent)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", "start-processing", "--all", "--status", "hold", "--yes", "--target-repo=github.com/example/foo", *extra],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 0
    assert entry_state_of(path) == "processing"


def _add_hold(tmp_path: pathlib.Path, *extra: str) -> int:
    body = tmp_path / "body.md"
    body.write_text(f"{AGENT_AWI_BODY}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", "add", "--target-repo", "github.com/example/repo", "--body-file", str(body), "--hold", *extra],
            home=tmp_path,
            now=_FIXED_DT,
        )
    return int(exc_info.value.code or 0)


def _saved(notes: pathlib.Path) -> list[pathlib.Path]:
    return sorted(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_agent_add_hold_without_user_instruction_is_rejected(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    _set_agent_environment(monkeypatch, agent=True)

    assert _add_hold(tmp_path) != 0

    assert not _saved(notes)
    err = capsys.readouterr().err
    for alternative in ("--start-processing", "`atk wi set-dependencies`", "--recheck", "--user-instruction"):
        assert alternative in err


@pytest.mark.parametrize("agent", [True, False], ids=["agent-with-instruction", "human"])
def test_add_hold_saves_with_user_instruction_or_for_humans(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, agent: bool
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    _set_agent_environment(monkeypatch, agent=agent)

    assert _add_hold(tmp_path, *(["--user-instruction"] if agent else [])) == 0

    (path,) = _saved(notes)
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["state"] == "hold"
    assert "hold_record" not in parsed[0]
