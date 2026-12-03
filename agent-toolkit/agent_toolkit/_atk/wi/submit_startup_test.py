from __future__ import annotations

import pathlib
import subprocess

import pytest

from agent_toolkit._atk import run_skill_state
from agent_toolkit._atk.wi import submit_startup
from agent_toolkit._testing import git_repository

_RUN = "b" * 32
_FAILURE = "[stderr] Not inside a trusted directory and --skip-git-repo-check was not specified."


@pytest.mark.parametrize(
    ("extra", "session", "expected"),
    [("", None, True), ('[stdout] {"type":"thread.started"}\n', None, False), ("", "saved-thread", False)],
)
def test_only_asserted_unstarted_codex_run_can_start_afresh(
    tmp_path: pathlib.Path, extra: str, session: str | None, expected: bool
) -> None:
    log = tmp_path / "launch.log"
    log.write_text(f"実行識別子: {_RUN}\n{extra}{_FAILURE}\n終了状態: exit code 1\n", encoding="utf-8")
    record = run_skill_state.RunRecord(
        input=run_skill_state.StartupInput(
            skill="agent-toolkit:wi-standards",
            run_id=_RUN,
            arguments=None,
            mode=None,
            free_text=None,
            accepted_scopes=["agent-toolkit:wi-standards"],
            target_repo=None,
            batch_manifest=None,
        ),
        work_dir=tmp_path,
        log_path=log,
        engine="codex",
        model="model",
        effort="medium",
        session_id=session,
        connection=None,
        remaining=30.0,
    )
    assert submit_startup.rejected_before_conversation(record) is expected
    log.unlink()
    assert not submit_startup.rejected_before_conversation(record)


def test_checkout_is_private_empty_and_not_the_worker_root(tmp_path: pathlib.Path) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        git_repository.run_git(tmp_path, "rev-parse", "--show-toplevel")
    checkout = submit_startup.checkout(tmp_path / "run.json")
    assert checkout == tmp_path / "checkout"
    root = git_repository.run_git(checkout, "rev-parse", "--show-toplevel").stdout.strip()
    assert pathlib.Path(root).resolve() == checkout.resolve()
    assert sorted(path.name for path in checkout.iterdir()) == [".git"]
    assert submit_startup.checkout(tmp_path / "run.json") == checkout
