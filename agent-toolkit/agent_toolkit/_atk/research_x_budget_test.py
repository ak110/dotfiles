import argparse
import datetime
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Barrier

import pytest

from agent_toolkit._atk import research_sources, research_x_budget, run_script
from agent_toolkit._testing.research_x_approval_support import approval_input

_NOW = datetime.datetime(2026, 11, 22, 6, tzinfo=datetime.UTC)
_TOKEN = "synthetic-weekly-x-approval-token-v1"


def _install_budget():
    return research_x_budget.install(research_sources.x_approval_path(), approval_input(), _TOKEN, now=_NOW)


def test_manual_preview_reads_while_first_approval_is_created(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "false")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_ENV", f"{research_sources.X_TOKEN_VARIABLE}={_TOKEN}")
    now = datetime.datetime.now(datetime.UTC)
    end = (now + datetime.timedelta(days=1)).isoformat()
    values = approval_input(
        billing_start=(now - datetime.timedelta(days=1)).isoformat(),
        billing_end=end,
        expires_at=end,
        weekly_cap=100,
        weekly_spent=10,
        billing_cap=95,
        billing_spent=20,
        unconfirmed=5,
    )
    request_path = tmp_path / "approval.json"
    request_path.write_text(json.dumps(values), encoding="utf-8")
    preview = argparse.Namespace(script_name="research-sources", script_args=["--preview-x-approval", str(request_path)])
    expected = {"remaining_microusd": 70, "has_previous_approval": False}
    path = research_sources.x_approval_path()
    stages = []
    transaction = research_x_budget._transaction

    @contextmanager
    def observe(opened_path, *, mode="rw"):
        with transaction(opened_path, mode=mode) as db:
            if mode != "ro":
                stages.append((opened_path == path, path.exists()))
                assert run_script.dispatch(preview) == 0, capsys.readouterr().err
                assert json.loads(capsys.readouterr().out)["x_approval"] == expected
            yield db

    monkeypatch.setattr(research_x_budget, "_transaction", observe)
    assert research_x_budget.install(path, values, _TOKEN, now=now, expected=70) == 70
    assert stages == [(False, False), (True, True)]
    assert run_script.dispatch(preview) == 1
    assert "同じ承認の枠は上書きできない" in capsys.readouterr().err


@pytest.mark.parametrize("damage", ["missing_table", "empty_schema", "truncated_file"])
def test_preview_and_install_preserve_error_for_incomplete_prior_approval(damage):
    path = research_sources.x_approval_path()
    _install_budget()
    if damage == "truncated_file":
        path.write_bytes(b"")
    else:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE used_approvals")
            if damage == "empty_schema":
                db.execute("DROP TABLE approval")
                db.execute("DROP TABLE uncertain")
    before = path.read_bytes()
    new = approval_input(approval_id="synthetic-renewal")
    with pytest.raises(research_x_budget.BudgetError, match="既存枠を確認"):
        research_x_budget.preview(path, new, _TOKEN, now=_NOW)
    with pytest.raises(research_x_budget.BudgetError, match="既存枠を確認"):
        research_x_budget.install(path, new, _TOKEN, now=_NOW, expected=10000)
    assert path.read_bytes() == before


def test_competing_initial_schema_publications_keep_the_committed_approval(monkeypatch):
    path = research_sources.x_approval_path()
    transaction = research_x_budget._transaction
    ready = Barrier(2, timeout=5)

    @contextmanager
    def observe(opened_path, *, mode="rw"):
        with transaction(opened_path, mode=mode) as db:
            if mode == "rwc":
                ready.wait()
            yield db

    def install(approval_id):
        try:
            result = research_x_budget.install(path, approval_input(approval_id=approval_id), _TOKEN, now=_NOW, expected=10000)
        except research_x_budget.BudgetError as error:
            result = str(error)
        return approval_id, result

    monkeypatch.setattr(research_x_budget, "_transaction", observe)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = dict(executor.map(install, ("approval-a", "approval-b")))

    saved = [approval_id for approval_id, result in results.items() if result == 10000]
    assert len(saved) == 1
    rejected = [result for result in results.values() if isinstance(result, str)]
    assert len(rejected) == 1 and "有効な週次Xの枠が残っている" in rejected[0]
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT approval_id FROM used_approvals").fetchall() == [(saved[0],)]
        assert db.execute("SELECT remaining FROM approval").fetchall() == [(10000,)]
    assert set(path.parent.glob(f".{path.name}.*")) == set()


def test_failed_initial_schema_keeps_approval_path_unpublished(monkeypatch):
    path = research_sources.x_approval_path()

    def reject_schema(_db):
        raise sqlite3.OperationalError("synthetic schema write failure")

    with monkeypatch.context() as failure:
        failure.setattr(research_x_budget, "_create_approval_schema", reject_schema)
        with pytest.raises(research_x_budget.BudgetError, match="既存枠を確認"):
            _install_budget()
    assert not path.exists()
    assert set(path.parent.glob(f".{path.name}.*")) == set()
    assert research_x_budget.preview(path, approval_input(), _TOKEN, now=_NOW) == (10000, False)
    assert _install_budget() == 10000
