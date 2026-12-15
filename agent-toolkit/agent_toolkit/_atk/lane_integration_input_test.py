"""manifestの入力検査の拒否文が、直し方に要る値を示すことを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_input, lane_integration_steps, lane_publication, run_command
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import _selection_with

_LANE_WIS = ["20261204-000000-001.md", "20261204-000000-002.md", "20261204-000000-003.md"]


def _input(tmp_path: pathlib.Path, manifest: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    path = tmp_path / "integration.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    args = argparse.Namespace(manifest=path, restart_review=False, target_branch="main", no_merge=False)
    return lane_integration_input.integration_input(args, record, reviewed="0" * 40, target=tmp_path)


def _check(tmp_path: pathlib.Path, manifest: dict[str, Any], record: dict[str, Any]) -> str:
    with pytest.raises(ValueError) as rejected:
        _input(tmp_path, manifest, record)
    return str(rejected.value)


def _record(tmp_path: pathlib.Path) -> dict[str, Any]:
    selected = tmp_path / "selection.yaml"
    _selection_with(selected, _LANE_WIS, integrated=False)
    return {"selection_file": str(selected), "lane": "lane-01"}


def test_wi_set_mismatch_names_missing_and_extra_wis_with_selection_source(tmp_path: pathlib.Path) -> None:
    record = _record(tmp_path)
    manifest = {"plans": [], "wis": [{"name": _LANE_WIS[0], "commands": []}, {"name": "other.md", "commands": []}]}

    message = _check(tmp_path, manifest, record)

    assert "manifestのWI集合が選定の今回のレーン集合と一致しない" in message
    assert f"選定原本{record['selection_file']}のレーンlane-01" in message
    assert f"足りないWI: {_LANE_WIS[1]}, {_LANE_WIS[2]}" in message
    assert "commands: []でwisへ並べ" in message and "processed_wis" in message
    assert "余分なWI: other.md" in message


def test_wi_set_mismatch_reports_fallback_to_recorded_allocation(tmp_path: pathlib.Path) -> None:
    record = _record(tmp_path)
    record["wis"] = _LANE_WIS[:2]
    pathlib.Path(record["selection_file"]).unlink()
    manifest = {"plans": [], "wis": [{"name": _LANE_WIS[0], "commands": []}]}

    message = _check(tmp_path, manifest, record)

    assert "読めないため登録の割当のWI（wis）" in message
    assert f"足りないWI: {_LANE_WIS[1]}。" in message and "余分なWI" not in message


def _with_states(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *states: str) -> dict[str, Any]:
    notes = tmp_path / "notes"
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    for name, state in zip(_LANE_WIS, states, strict=True):
        wi_entry_files.entry_path(notes, name, state=state).write_text(
            f"---\ntype: awi\nstate: {state}\nsource: test\n---\n\n# {name}\n", encoding="utf-8"
        )
    return _record(tmp_path)


def _idle_rows() -> list[dict[str, Any]]:
    return [{"name": name, "commands": []} for name in _LANE_WIS]


@pytest.mark.parametrize("state", ["hold", "inbox"])
def test_processed_wis_rejects_untouched_hold_or_inbox_wi(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    record = _with_states(tmp_path, monkeypatch, "processing", state, "adopted")
    manifest = {"plans": [], "wis": _idle_rows(), "processed_wis": list(_LANE_WIS)}

    message = _check(tmp_path, manifest, record)

    assert f"{_LANE_WIS[1]}（{state}）" in message and "processed_wisから外す" in message
    assert _LANE_WIS[0] not in message and _LANE_WIS[2] not in message


def test_omitted_processed_wis_with_hold_wi_asks_for_explicit_processed_wis(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _with_states(tmp_path, monkeypatch, "processing", "hold", "adopted")

    message = _check(tmp_path, {"plans": [], "wis": _idle_rows()}, record)

    assert f"{_LANE_WIS[1]}（hold）" in message and "processed_wisに今回処置したWIだけを明示" in message


def test_processed_wis_accepts_deferred_processing_and_finished_wis(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _with_states(tmp_path, monkeypatch, "processing", "hold", "rejected")
    manifest = {"plans": [], "wis": _idle_rows(), "processed_wis": [_LANE_WIS[0], _LANE_WIS[2]]}

    accepted = _input(tmp_path, manifest, record)

    assert accepted["processed_wis"] == [_LANE_WIS[0], _LANE_WIS[2]]


@pytest.mark.parametrize(
    "case",
    [
        "narrowed",
        "other-argv",
        "succeeded",
        "timed-out",
        "signal",
        "failure",
        "same-head",
        "not-ancestor",
        "unknown-head",
        "unreadable",
    ],
)
def test_previous_failure_is_handed_only_for_test_failure_of_ancestor_candidate(tmp_path: pathlib.Path, case: str) -> None:
    """前回の同じ段が同じargvの試験の失敗で終わり、そのHEADが今のHEADの真の祖先の時だけ渡す。  pyfltr: allow-comment"""
    repo = git_repository.init_repository(tmp_path / "repo", files={"a.txt": "1\n"}, commit_message="基点")
    first = git_repository.git_output(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("2\n", encoding="utf-8")
    second = git_repository.commit_all(repo, "修正")
    sibling = git_repository.git_output(repo, "commit-tree", f"{first}^{{tree}}", "-p", first, "-m", "合成し直した候補")
    argv = ["checker", "--integration", first]
    observed: dict[str, Any] = {
        "argv_digest": run_command.argv_digest(["other"] if case == "other-argv" else argv),
        "child_exit_code": 0 if case == "succeeded" else 1,
        "timed_out": case == "timed-out",
        "signal": 15 if case == "signal" else None,
        "failure": "保存に失敗" if case == "failure" else None,
        "git_head": {"same-head": second, "not-ancestor": sibling, "unknown-head": "0" * 40}.get(case, first),
    }
    previous = tmp_path / "record.json"
    previous.write_text("{" if case == "unreadable" else json.dumps(observed), encoding="utf-8")
    record = {"previous_integration": {"results": {"verification-project-0": {"record_path": str(previous)}}}}

    handed = lane_integration_steps._previous_failure(record, "verification-project-0", argv, repo)  # noqa: SLF001

    assert handed == (str(previous) if case == "narrowed" else None)
    assert lane_integration_steps._previous_failure(record, "verification-project-1", argv, repo) is None  # noqa: SLF001


def _reprocessing_record(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """前回の統合で`_LANE_WIS[0]`を処置済みとして最終化した、選定原本のない割当の所有登録を返す。  pyfltr: allow-comment"""
    _with_states(tmp_path, monkeypatch, "processing", "processing", "processing")
    return {"lane": "lane-01", "selection_file": None, "wis": list(_LANE_WIS), "processed_wis": [_LANE_WIS[0]]}


def _finalized_integration(record: dict[str, Any], repo: pathlib.Path, manifest: dict[str, Any]) -> str:
    head = git_repository.git_output(repo, "rev-parse", "HEAD")
    record["integration"] = {
        "phase": "finalized",
        "integrated_head": head,
        "input": {"reviewed_head": head, "target": str(repo), "branch": "main", "no_merge": False, "manifest": manifest},
    }
    return head


def _input_at(
    path: pathlib.Path, manifest: dict[str, Any], record: dict[str, Any], *, reviewed: str, target: pathlib.Path
) -> dict[str, Any]:
    path.write_text(json.dumps(manifest), encoding="utf-8")
    args = argparse.Namespace(manifest=path, restart_review=False, target_branch="main", no_merge=False)
    return lane_integration_input.integration_input(args, record, reviewed=reviewed, target=target)


@pytest.mark.parametrize("explicit", [True, False])
def test_processed_wis_rejects_wi_processed_by_previous_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    record = _reprocessing_record(tmp_path, monkeypatch)
    manifest: dict[str, Any] = {"plans": [], "wis": _idle_rows()}
    if explicit:
        manifest["processed_wis"] = _LANE_WIS[:2]

    message = _check(tmp_path, manifest, record)

    assert f"processed_wisに前回までの統合で処置済みのWIがある: {_LANE_WIS[0]}。" in message
    assert ("wisにcommands: []で並べる" if explicit else "当回の処置分だけをprocessed_wisに明示する") in message


def test_processed_wis_accepts_only_wis_processed_this_time(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = _reprocessing_record(tmp_path, monkeypatch)
    manifest = {"plans": [], "wis": _idle_rows(), "processed_wis": [_LANE_WIS[1]]}

    assert _input(tmp_path, manifest, record)["processed_wis"] == [_LANE_WIS[1]]


@pytest.mark.parametrize("case", ["same-input", "append-unsent", "append-sent", "target-moved"])
def test_reprocessing_previous_wis_is_allowed_only_on_regular_paths(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """同じ入力の再開と、前回の未送信の最終化に続く統合だけが前回の処置済みWIを再び含められる。

    未送信なら統合先が前回の統合結果から進んでいても受け付け（前回分は履歴へ移る）、
    送信済みの前回分へ重ねる入力は、統合先が前回の統合結果のままでも拒否する。  pyfltr: allow-comment
    """
    record = _reprocessing_record(tmp_path, monkeypatch)
    repo = git_repository.init_repository(tmp_path / "repo", files={"a.txt": "1\n"}, commit_message="前回の統合")
    previous = {"plans": [], "wis": _idle_rows(), "processed_wis": [_LANE_WIS[0]]}
    head = _finalized_integration(record, repo, previous)
    reviewed = head
    current = {"plans": [], "wis": _idle_rows(), "processed_wis": [_LANE_WIS[0], _LANE_WIS[1]]}
    if case == "same-input":
        current = previous
    elif case in {"append-unsent", "append-sent"}:
        (repo / "a.txt").write_text("2\n", encoding="utf-8")
        reviewed = git_repository.commit_all(repo, "補正")
        git_repository.git_output(repo, "reset", "--hard", head)
    else:
        (repo / "a.txt").write_text("2\n", encoding="utf-8")
        reviewed = git_repository.commit_all(repo, "統合先へ他の変更が入った")
    if case == "append-sent":
        # 追跡refが前回の統合結果を含む状態。追跡refの照合自体はlane_publicationの試験が確かめる。  pyfltr: allow-comment
        monkeypatch.setattr(lane_publication, "unpublished_reason", lambda *_args: None)

    if case == "append-sent":
        with pytest.raises(ValueError, match=f"前回までの統合で処置済みのWIがある: {_LANE_WIS[0]}"):
            _input_at(tmp_path / "integration.json", current, record, reviewed=reviewed, target=repo)
    else:
        accepted = _input_at(tmp_path / "integration.json", current, record, reviewed=reviewed, target=repo)
        assert accepted["processed_wis"] == current["processed_wis"]
