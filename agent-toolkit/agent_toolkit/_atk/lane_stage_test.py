from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_toolkit._atk import config_settings, lane_cleanup, lane_records, lane_retirement, lane_stage
from agent_toolkit._atk.lane_stage import Stage
from agent_toolkit._atk.loop import boot_state, lane_presence
from agent_toolkit._common import private_notes
from agent_toolkit._testing import git_repository, lane_support
from agent_toolkit._testing.wi_entry_files import entry_path, write_awi

pytestmark = [
    pytest.mark.usefixtures("own_process_tree", "leaf_git_commands"),
    pytest.mark.cpu_limit(3.0, reason="実Gitのレーンを1つ作り、回収の一覧まで実際の処理で読む。"),
]

_FIRST = "20261207-100000-001.md"
_SECOND = "20261207-100000-002.md"
_HEAD = "0" * 40
_BRANCH = f"handoff/lane-01-{_HEAD}"
_FINALIZED = {"phase": "finalized"}
_HANDOFF = {"head": _HEAD, "merge_branch": _BRANCH, "finished": [_FIRST, _SECOND], "unfinished": []}
_PARTLY = {_FIRST: "adopt"}
_ALL = {_FIRST: "adopt", _SECOND: "reject"}
_RETURNED = f"先端: {_HEAD}\n\n## 列から戻した変更\n\n続きのブランチ: `{_BRANCH}`\n"


@pytest.fixture(name="lane")
def _lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[pathlib.Path, pathlib.Path]:
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="初期状態")
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args, **_kwargs: notes)
    lane_support.allow_lanes(monkeypatch, 3)
    _, record = lane_support._create(tmp_path, monkeypatch, capsys)
    return pathlib.Path(record["record_path"]), notes


@pytest.mark.parametrize(
    ("fields", "body", "expected"),
    [
        pytest.param({}, "", Stage.WORKING, id="started"),
        pytest.param({"integration": _FINALIZED, "treatments": _PARTLY}, "", Stage.WORKING, id="partly-integrated"),
        pytest.param({"integration": {"phase": "git-integrated"}}, "", Stage.INTEGRATING, id="integrating"),
        pytest.param({"integration": _FINALIZED, "treatments": _ALL}, "", Stage.INTEGRATED, id="integrated"),
        pytest.param(
            {"integration": _FINALIZED, "treatments": _ALL, "early_removed_head": _HEAD}, "", Stage.REMOVED, id="early-removed"
        ),
        pytest.param({"handoff_pending": _HANDOFF}, "", Stage.SUBMITTING, id="submitting"),
        pytest.param({"handoff": _HANDOFF}, f"先端: {_HEAD}\n", Stage.SUBMITTED, id="submitted"),
        pytest.param({"handoff": _HANDOFF, "treatments": _ALL}, "", Stage.SUBMITTED, id="submitted-and-settled"),
        pytest.param({"handoff": _HANDOFF | {"finished": [_FIRST]}}, "", Stage.WORKING, id="submitted-and-continued"),
        pytest.param({"handoff": _HANDOFF}, _RETURNED, Stage.RETURNED, id="returned"),
        pytest.param({"handoff": _HANDOFF}, f"{_RETURNED}\n先端: {_HEAD}\n", Stage.SUBMITTED, id="submitted-again"),
        pytest.param(
            {"integration": _FINALIZED, "treatments": _PARTLY, "recovery": {"phase": "done", "suspended": True}},
            "",
            Stage.SUSPENDED,
            id="suspended",
        ),
    ],
)
def test_every_view_shows_the_stage_of_the_lane(
    lane: tuple[pathlib.Path, pathlib.Path], fields: dict[str, Any], body: str, expected: Stage
) -> None:
    path, notes = lane
    for name in (_FIRST, _SECOND):
        write_awi(notes, name)
    with entry_path(notes, _FIRST).open("a", encoding="utf-8") as stream:
        stream.write(f"\n{body}")
    record = json.loads(path.read_text(encoding="utf-8")) | {"wis": [_FIRST, _SECOND]} | fields
    lane_records.save(path, record)

    assert lane_stage.stage(record) is expected
    line = boot_state._lane_line(record, path, frozenset(), 0.0, None)
    assert f"段階: {expected}\n" in line
    [row], _ = lane_cleanup.summarize_resources(frozenset())
    assert row["stage"] == expected

    delivered = expected in {Stage.INTEGRATED, Stage.REMOVED, Stage.SUBMITTED}
    stopped = [row | {"worker_running": False, "delete_action": "retained"}]
    if lane_records.recovered(record):
        return
    repository = config_settings.ConfiguredRepository(
        "example", pathlib.Path(record["repo"]), pathlib.Path(record["common_dir"])
    )
    scope = cast(Any, SimpleNamespace(repository=repository, lane_limit=3))
    usage = lane_presence.usage(scope, stopped)
    assert usage.states == ((lane_presence.RECOVERY if delivered else lane_presence.STOPPED),)
    _, idle = lane_presence.classify(stopped, {_FIRST, _SECOND})
    assert bool(idle) is not delivered


@pytest.mark.parametrize(("state", "expected"), [("inbox", Stage.SUBMITTED), ("processing", Stage.WORKING)])
def test_lane_works_again_after_it_reclaims_a_released_wi(
    lane: tuple[pathlib.Path, pathlib.Path], state: str, expected: Stage
) -> None:
    path, notes = lane
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND, state=state)
    handoff = _HANDOFF | {"finished": [_FIRST], "unfinished": [_SECOND]}
    record = json.loads(path.read_text(encoding="utf-8")) | {"wis": [_FIRST, _SECOND], "handoff": handoff}

    assert lane_stage.stage(record) is expected
    assert lane_retirement.handed_off(record, _HEAD) is (expected is Stage.SUBMITTED)
