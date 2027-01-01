import contextlib
import datetime
import pathlib
from collections.abc import Generator
from typing import Any

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import config_approvals
from agent_toolkit._atk.wi import add, entries, frontmatter, sync, uwi, uwi_scan
from agent_toolkit._testing import git_repository

_ARGUMENTS = ["set", "claude_code_mode", "false"]


class _Mutation:
    def commit(self, _message: str, _paths: Any) -> None:
        pass


class _Storage(sync.Storage):
    @contextlib.contextmanager
    def mutation(self, *_args: Any, **_options: Any) -> Generator[Any]:
        with modelcheck.lock("notes", label="排他"):
            yield _Mutation()


@pytest.mark.parametrize(("scope", "limit"), [("once", 1), ("count:2", 2)])
@pytest.mark.parametrize("withdrawn", [False, True], ids=["kept", "withdrawn"])
def test_every_order_of_runs_and_a_withdrawal_stays_within_the_approval(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scope: str, limit: int, withdrawn: bool
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="fixture")
    monkeypatch.setattr(uwi_scan, "private_notes_root", lambda: notes)
    change = config_approvals.normalize(_ARGUMENTS)
    assert change is not None
    local = sync.Storage(local_only=True)
    (name,) = add.add_entries(
        notes,
        messages=[
            config_approvals.render_message(
                config_approvals.build_request(change, scope=scope),
                command=config_approvals.command_text(_ARGUMENTS),
                reason="試験",
            )
        ],
        target_repo="github.com/example/repo",
        source="test",
        now=datetime.datetime(2026, 11, 24, tzinfo=datetime.UTC),
        entry_type="uwi",
        question_type="choice",
        storage=local,
    )
    assert uwi.answer_uwi(notes, filename=name, answer=config_approvals.ALLOW_CHOICE, storage=local)
    path = entries.entry_path(notes, name)
    approved = path.read_text(encoding="utf-8")

    events: list[str] = []
    read, write = entries.iter_entries, frontmatter.write_entry_text

    def iter_entries(*args: Any, **options: Any) -> Any:
        modelcheck.step("uwi", write=False, label="読む")
        events.append("read")
        return list(read(*args, **options))

    def write_entry_text(target: pathlib.Path, text: str) -> None:
        modelcheck.step("uwi", write=True, label="書く")
        write(target, text)

    monkeypatch.setattr(entries, "iter_entries", iter_entries)
    monkeypatch.setattr(frontmatter, "write_entry_text", write_entry_text)
    monkeypatch.setattr(sync, "DEFAULT_STORAGE", _Storage(local_only=True))

    def setup() -> None:
        events.clear()
        path.write_text(approved, encoding="utf-8")

    def withdraw() -> None:
        assert uwi.answer_uwi(notes, filename=name, answer=config_approvals.DENY_CHOICE, storage=sync.DEFAULT_STORAGE)
        events.append("withdrawn")

    def consume() -> str | None:
        return config_approvals.consume(change)

    actors = {"A": consume, "B": consume, **({"C": withdraw} if withdrawn else {})}
    explorer = modelcheck.ThreadExplorer(actors, setup, step_timeout=30.0, count_equivalent=False)
    granted = set()
    for run in explorer:
        if run.equivalent:
            continue
        assert not run.exceptions and not run.deadlock, (run.schedule, run.exceptions)
        allowed = [run.returns[actor] for actor in "AB"].count(name)
        granted.add(allowed)
        assert allowed <= (min(limit, events.index("withdrawn")) if withdrawn else limit), run.schedule
        assert withdrawn or allowed == limit, run.schedule
        assert consume() is None, run.schedule
    assert explorer.outcome is modelcheck.Outcome.EXHAUSTIVE
    assert granted == (set(range(limit + 1)) if withdrawn else {limit})
