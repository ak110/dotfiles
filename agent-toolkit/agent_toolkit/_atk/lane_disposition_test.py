"""統合と公開前の照合が使う、WI 1件の処置の区分を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import types
from typing import Any

import pytest

from agent_toolkit._atk import lane_deferred, lane_publication
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._testing.wi_entry_files import with_observation

_OID = "a" * 40
_OBSERVED = with_observation("# 件名\n", commit=_OID, earliest="2026-12-23T00:00:00+09:00")
_PARTIAL = "# 件名\n\n" + partial_record.body(_OID)


@pytest.mark.parametrize(
    ("state", "text", "planned", "covered", "expected"),
    [
        ("adopted", _OBSERVED, "partial", False, "adopted"),
        ("rejected", _OBSERVED, None, False, "rejected"),
        ("processing", _OBSERVED, "partial", False, "partial"),
        ("processing", _OBSERVED, None, False, "observation"),
        ("inbox", _OBSERVED, None, False, "observation"),
        ("processing", "# 件名\n", "adopted", False, "adopted"),
        ("inbox", _PARTIAL, None, True, "partial"),
        ("inbox", _PARTIAL, None, False, None),
        ("processing", "# 件名\n", None, True, None),
        ("processing", _OBSERVED + "\n" + partial_record.body(_OID), None, True, "partial"),
        ("processing", _OBSERVED + "\n" + partial_record.body(_OID), None, False, "observation"),
        ("processing", with_observation(_PARTIAL, commit=_OID), None, True, "observation"),
    ],
)
def test_disposition_is_decided_in_one_place(
    state: str, text: str, planned: lane_deferred.Disposition | None, covered: bool, expected: str | None
) -> None:
    assert lane_deferred.disposition(state, text, planned=planned, recorded=lambda _heads: covered) == expected


def test_observation_steps_agree_on_one_wi(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """観測待ちのWIを、延期の候補・統合前の照合・公開前の照合・報告の受理のどれでも延期と扱う。  pyfltr: allow-comment"""
    name = "20261222-000000-001.md"
    found = [(tmp_path / name, "repo", _OBSERVED, "processing", "awi")]
    monkeypatch.setattr(lane_deferred.locations, "private_notes_root", lambda: tmp_path)
    monkeypatch.setattr(lane_deferred.entries, "read_named_entries", lambda *_a, **_kw: (found, []))
    monkeypatch.setattr(lane_deferred.git_remote, "resolve_repo_identifier", lambda _tree: "repo")
    monkeypatch.setattr(lane_deferred.git_command, "run", lambda *_a, **_kw: type("Result", (), {"returncode": 0})())
    monkeypatch.setattr(lane_deferred.lane_records, "is_ancestor", lambda _tree, _commit, head: head == "reviewed")
    monkeypatch.setattr(lane_deferred, "wi_commits", lambda *_a: {name: {_OID}})
    monkeypatch.setattr(lane_deferred.lane_records, "git", lambda _tree, *_args: _OID)
    assert set(lane_deferred.observed_deferred_wis([name], tmp_path, "reviewed")) == {name}
    assert lane_deferred.integrating_deferred_wis([name], tmp_path, "target", "reviewed", ()) == {name}
    assert lane_deferred.integrating_deferred_problems([name], tmp_path, "target", "reviewed", ()) == []
    assert lane_publication._settlement(tmp_path, frozenset({_OID}), "processing", _OBSERVED, None) == "observation"
    outcome = types.SimpleNamespace(deferred=[types.SimpleNamespace(awi=name, commit=_OID)])
    report: Any = types.SimpleNamespace(phase="integrated", outcome=outcome)
    for treatment, count in (("observe", 0), ("untouched", 0), ("continue", 1)):
        saved = {"input": {"wis": [{"name": name, "treatment": treatment}]}}
        record: Any = {"repo": str(tmp_path), "wis": [name], "integration": saved}
        problems = lane_deferred.reported_deferred_problems(record, report)
        assert len(problems) == count and all("`outcome.deferred`から外す" in problem for problem in problems)
