"""統合と公開前の照合が使う、WI 1件の処置の区分を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import types
from typing import Any

import pytest

from agent_toolkit._atk import lane_deferred, lane_integration_steps, lane_publication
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


@pytest.mark.parametrize(
    ("operations", "partial_continue", "expected"),
    [
        (["adopt"], False, "adopted"),
        (["reject"], False, "rejected"),
        (["return-to-inbox"], False, "partial"),
        (["hold"], False, "partial"),
        ([], True, "partial"),
        ([], False, None),
        (["edit"], False, None),
    ],
)
def test_planned_disposition_follows_the_manifest_row(
    operations: list[str], partial_continue: bool, expected: str | None
) -> None:
    row: dict[str, Any] = {"name": "wi.md", "commands": [["atk", "wi", operation, "wi.md"] for operation in operations]}
    if partial_continue:
        row["partial_continue"] = True
    assert lane_integration_steps.planned_disposition(row) == expected


@pytest.mark.parametrize("partial_continue", [False, True], ids=["deferred", "partial"])
def test_integration_steps_agree_on_a_declared_partial_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, partial_continue: bool
) -> None:
    """途中成果と宣言したWIを、延期の候補・統合前の照合・所有の引き渡しのどれでも延期と扱わない。  pyfltr: allow-comment"""
    name = "20261222-000000-001.md"
    row: dict[str, Any] = {"name": name, "commands": []} | ({"partial_continue": True} if partial_continue else {})
    manifest = {"wis": [row]}
    found = [(tmp_path / name, "repo", _OBSERVED, "processing", "awi")]
    monkeypatch.setattr(lane_deferred.locations, "private_notes_root", lambda: tmp_path)
    monkeypatch.setattr(lane_deferred.entries, "read_named_entries", lambda *_a, **_kw: (found, []))
    monkeypatch.setattr(lane_deferred.git_remote, "resolve_repo_identifier", lambda _tree: "repo")
    monkeypatch.setattr(lane_deferred.git_command, "run", lambda *_a, **_kw: type("Result", (), {"returncode": 0})())
    monkeypatch.setattr(lane_deferred.lane_records, "is_ancestor", lambda _tree, _commit, head: head == "reviewed")
    monkeypatch.setattr(lane_deferred, "wi_commits", lambda *_a: {name: {_OID}})
    monkeypatch.setattr(
        lane_deferred.lane_records,
        "git",
        lambda _tree, *args: "" if args[0] == "rev-list" and "--ignore-missing" in args else _OID,
    )
    deferred = not partial_continue
    assert set(lane_deferred.observed_deferred_wis(manifest, {name}, tmp_path, "reviewed")) == ({name} if deferred else set())
    assert lane_deferred.integrating_deferred_wis(manifest, {name}, tmp_path, "target", "reviewed", ()) == (
        {name} if deferred else set()
    )
    assert lane_deferred.integrating_deferred_problems(manifest, {name}, (), tmp_path, "target", "reviewed", ()) == ([], [])
    plan = lane_integration_steps.planned_disposition(row)
    assert lane_publication._settlement(tmp_path, frozenset({_OID}), "processing", _OBSERVED, plan) == (
        "observation" if deferred else "partial"
    )
    published = _OBSERVED if deferred else _OBSERVED + "\n" + partial_record.body(_OID)
    assert lane_publication._settlement(tmp_path, frozenset({_OID}), "processing", published, None) == (
        "observation" if deferred else "partial"
    )
    monkeypatch.setattr(
        lane_deferred.entries,
        "read_named_entries",
        lambda *_a, **_kw: ([(tmp_path / name, "repo", published, *found[0][3:])], []),
    )
    record: Any = {"repo": str(tmp_path), "wis": [name], "integration": {"input": {"manifest": manifest}}}
    outcome = types.SimpleNamespace(deferred=[types.SimpleNamespace(awi=name, commit=_OID)])
    report: Any = types.SimpleNamespace(phase="integrated", outcome=outcome)
    problems = lane_deferred.reported_deferred_problems(record, report)
    assert len(problems) == (0 if deferred else 1)
    assert deferred or "`outcome.deferred`から外す" in problems[0]
