from __future__ import annotations

import datetime
import json
import os
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit._atk.loop import boot_state, children, release_items, runner, snapshot, supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ops, _started  # noqa: F401
from agent_toolkit._atk.wi import provisional
from agent_toolkit._common import agents_db, private_notes, state_paths
from agent_toolkit._testing import agent_rows
from agent_toolkit._testing.lane_support import hold_leases
from agent_toolkit._testing.process_loop_snapshot_support import init_notes, setup_supervisor_and_lanes, unavailable_resources
from agent_toolkit._testing.runner_support import add_child, add_failed_start

_NOW = 1_796_640_000
_SESSIONS = [
    {
        "session_id": "worker-1",
        "label": "lane-01の担当",
        "engine": "claude",
        "model": "opus",
        "effort": "medium",
        "status": "completed",
        "result_available": True,
    },
    {"session_id": "worker-2", "status": "running"},
]


def _answer(monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int = 0) -> None:
    result = subprocess.CompletedProcess([], returncode, stdout, "")
    monkeypatch.setattr(children, "atk", lambda *_args, **_kwargs: result)


@pytest.fixture(name="case")
def _case(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    notes = init_notes(tmp_path, _NOW)
    directory = setup_supervisor_and_lanes(tmp_path, _NOW, monkeypatch)
    unavailable_resources(monkeypatch)
    _answer(monkeypatch, json.dumps({"sessions": _SESSIONS}))
    return directory, notes


_LONG_RECORD = "# develop公開 pub9\n" + "- 途中の経過\n" * 120 + "- 残: sthenoの反映\n"


def _parts(text: str) -> dict[str, str]:
    sections = [part.partition("\n\n") for part in text.split("\n### ")[1:]]
    return {title.partition("（")[0]: body.strip() for title, _, body in sections}


def test_the_boot_state_covers_lanes_workers_and_unfinished_publications(case: tuple[pathlib.Path, pathlib.Path]) -> None:
    directory, notes = case
    publications = directory.parent / "publications"
    for name, body in (("short", "developへ送信済み"), ("long", _LONG_RECORD)):
        (publications / name).mkdir(parents=True)
        (publications / name / "pending.md").write_text(body, encoding="utf-8")

    rendered = boot_state.text(directory, notes, "sup-session-1", now=_NOW)
    assert "### 担当\n\n" in rendered
    assert "### レーン\n\n" in rendered
    assert "### 担当（`atk agents list`）" not in rendered
    assert "起動直後のレーン回収の判断もこれを使い、一覧を取り直さない。" in rendered
    parts = _parts(rendered)

    assert list(parts) == ["処理量とキュー", "保留の見直し", "レーン", "担当", "満員で断られた起動", "完了していない公開"]
    assert parts["満員で断られた起動"] == "なし"
    assert parts["処理量とキュー"].startswith("- 処理量(3時間): ")
    lanes = parts["レーン"]
    assert "残り2件（20261207-100200-001.md、20261207-100300-001.md）、処置済み0件" in lanes
    assert "submitted" in lanes and "段階: 作業中" in lanes
    assert "他のセッションが所有するWIを含む" in lanes
    assert "lane-03" not in lanes, "回収を終えた登録は載せない"
    assert "- lane-01の担当: worker-1（claude/opus/medium、completed、結果は未回収）" in parts["担当"]
    assert "- 名前なし: worker-2（running）" in parts["担当"]
    pending = parts["完了していない公開"]
    assert "> developへ送信済み" in pending
    assert f"{publications / 'long' / 'pending.md'}（122行。扱う時に開く）" in pending and "途中の経過" not in pending
    assert "> develop公開 pub9" in pending and "> 末尾: 残: sthenoの反映" in pending


def test_boot_summary_skips_what_it_does_not_show(
    case: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, notes = case
    shown = snapshot.format_text(snapshot.collect(directory, notes, now=_NOW)).splitlines()

    def unexpected(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("要約に出ない項目を集計した")

    monkeypatch.setattr(release_items, "collect", unexpected)
    monkeypatch.setattr(snapshot, "_collect_lanes", unexpected)
    lines = _parts(boot_state.text(directory, notes, "sup-session-1", now=_NOW))["処理量とキュー"].splitlines()

    assert len(lines) >= 5
    assert [line.removeprefix("- ") for line in lines] == [
        line
        for line in shown
        if line.startswith(("処理量(", "キュー: ", "公開担当の", "資源: ", "- github.com/")) or "以上放置された" in line
    ]


def test_uncollected_results_of_an_ended_launcher_are_marked_for_adoption(
    case: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, notes = case

    def agents() -> str:
        return _parts(boot_state.text(directory, notes, "sup-session-1", now=_NOW))["担当"]

    assert "transfer-ownership" not in agents()
    rows = [
        {"session_id": agent_id, "status": "completed", "label": agent_id, "result_available": True}
        for agent_id in ("a2-left", "a2-waited", "a2-direct")
    ]
    rows.append({"session_id": "a2-refused", "status": "starting", "label": "一覧の後に失敗した担当"})
    _answer(monkeypatch, json.dumps({"sessions": rows}))
    add_child("a2-ended", None, status="completed", label="終えた親", received=True)
    add_child("a2-working", None, status="running", label="動いている親")
    add_child("a2-left", "a2-ended", status="completed", label="a2-left")
    add_child("a2-waited", "a2-working", status="completed", label="a2-waited")
    add_child("a2-direct", None, status="completed", label="a2-direct")
    add_failed_start("a2-refused", "a2-ended", label="a2-refused", owner_root="sup-session-1")
    add_failed_start("a2-refused-waited", "a2-working", label="a2-refused-waited", owner_root="sup-session-1")
    add_failed_start("a2-refused-elsewhere", "a2-ended", label="a2-refused-elsewhere")
    ended = agents_db.parents_ended()
    del ended["a2-refused"]
    monkeypatch.setattr(agents_db, "parents_ended", lambda: ended)
    listed = agents()
    assert "一覧の後に失敗した担当" not in listed
    assert [line for line in listed.splitlines() if "は終了" in line] == [
        "- a2-left: a2-left（completed、結果は未回収、起動した担当a2-endedは終了）",
        "- a2-refused: a2-refused（claude、failed、起動の失敗は未回収、起動した担当a2-endedは終了）",
    ]
    assert "a2-refused-waited" not in listed and "a2-refused-elsewhere" not in listed
    assert "`atk agents transfer-ownership --predecessor-session-id <起動した担当> --session-id <その行のID>`" in listed


def test_accumulated_publications_stay_small_and_newest_first(tmp_path: pathlib.Path) -> None:
    for index in range(41):
        path = tmp_path / "publications" / f"dotfiles-{index:02}" / "pending.md"
        path.parent.mkdir(parents=True)
        path.write_text(_LONG_RECORD, encoding="utf-8")
        os.utime(path, (index, index))
    rows = list(boot_state.publications(boot_state.publication_records(tmp_path)))
    assert len(rows) == 41 and "dotfiles-40" in rows[0] and "dotfiles-00" in rows[-1]
    assert max(map(len, rows)) < len(str(tmp_path)) + 400


def test_new_orchestrator_gets_review_condition_counts_without_evidence(
    case: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, notes = case
    state = tmp_path / "intake-state"
    state.mkdir()
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    content = {
        "due": {"decision": {"status": "waiting", "reconsideration": {"kind": "time", "at": "2000-01-01T00:00:00Z"}}},
        "unknown": {"decision": {"status": "waiting", "reason": "内部資料"}},
        "future": {
            "decision": {
                "status": "waiting",
                "reconsideration": {
                    "kind": "event",
                    "event": "mr:example/2",
                    "recorded_at": datetime.datetime.fromtimestamp(_NOW + 1, datetime.UTC).isoformat(),
                    "evidence": "audit:456",
                },
            }
        },
    }
    (state / "improvement-intake.json").write_text(json.dumps(content), encoding="utf-8")
    parts = _parts(boot_state.text(directory, notes, "sup-session-1", now=_NOW))
    rendered = parts["保留の見直し"]
    assert "再開可 1件" in rendered and "条件未設定 1件" in rendered
    assert "内部資料" not in rendered
    assert "保留の解除や承認ではない" in rendered
    later = _parts(boot_state.text(directory, notes, "sup-session-1", now=_NOW + 1))["保留の見直し"]
    assert "再開可 2件" in later and "条件未設定 1件" in later
    assert "audit:456" not in later


def test_an_unreadable_part_is_named_and_does_not_stop_the_launch(
    case: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, notes = case
    _answer(monkeypatch, "接続できない", returncode=1)
    parts = _parts(boot_state.text(directory, notes, "sup-session-1", now=_NOW))
    assert parts["担当"].startswith("読めなかった（") and "`atk agents list`で読む" in parts["担当"]
    assert "lane-01" in parts["レーン"], "他の部分は載る"
    assert parts["完了していない公開"] == "なし"


@pytest.mark.parametrize(("model_type", "attached"), [("orchestrate", True), ("review", False)])
def test_only_a_newly_submitted_orchestrator_gets_the_boot_state(
    case: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch, model_type: str, attached: bool
) -> None:
    directory, notes = case
    submitted: list[dict[str, Any]] = []
    collected: list[float] = []

    def atk(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["agents", "start-submit"]:
            submitted.append(json.loads(pathlib.Path(args[-1]).read_text(encoding="utf-8"))["arguments"])
            return subprocess.CompletedProcess(args, 0, "{}", "")
        state = {"request_status": "pending" if submitted else "not_found"}
        return subprocess.CompletedProcess(args, 0, json.dumps(state), "")

    def text(*_args: object, now: float) -> str:
        collected.append(now)
        return boot_state.HEADING

    monkeypatch.setattr(children, "atk", atk)
    monkeypatch.setattr(private_notes, "default_private_notes", lambda: notes)
    monkeypatch.setattr(boot_state, "text", text)
    policy = provisional.Policy("agent-toolkit", "非公開の根拠", "候補を再確認する", "解除の条件")
    monkeypatch.setattr(provisional, "current", lambda root, cwd, **_: {"sample.md": policy})
    operations = runner.AgentsOperations(directory)

    class ReviewArguments(supervisor_records.AuditArguments):
        step: str
        prompt: str

    arguments: supervisor_records.OrchestratorArguments | ReviewArguments
    if model_type == "orchestrate":
        arguments = {
            "step": model_type,
            "prompt": "動く",
            "cwd": str(directory),
            "label": "orchestrator",
            "claude_quota_override": "試験",
        }
    else:
        arguments = {
            "step": model_type,
            "prompt": "動く",
            "cwd": str(directory),
            "label": "audit",
            "claude_quota_override": "試験",
            "role": "audit",
            "params": {},
        }
    launched = [operations.start("key", arguments) for _ in range(2)]
    assert [bool(launch.policies) for launch in launched] == [attached] * 2
    assert [boot_state.HEADING in call["prompt"] for call in submitted] == [attached]
    prompt = submitted[0]["prompt"]
    assert (policy.rule in prompt) == attached
    assert (policy.target in prompt) == attached
    assert policy.basis not in prompt
    assert (f"（解除: {policy.release}）" in prompt) == attached
    assert len(collected) == int(attached)
    assert arguments["prompt"] == "動く"


def test_lane_keeps_delegate_ids_after_disappearing_from_list(
    case: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, notes = case
    held = hold_leases(monkeypatch, {"20261207-100200-001.md": "worker-1", "20261207-100300-001.md": "worker-2"})

    def lanes() -> str:
        return _parts(boot_state.text(directory, notes, "sup-session-1", now=_NOW))["レーン"]

    running = lanes()
    assert "委譲先: worker-1、worker-2" in running and "send-message" not in running
    _answer(monkeypatch, json.dumps({"sessions": [_SESSIONS[1]]}))
    assert "担当一覧にないworker-1は`atk agents send-message`" in lanes()
    _answer(monkeypatch, json.dumps({"sessions": []}))
    assert "担当一覧にないworker-1、worker-2は`atk agents send-message`" in lanes()
    held.clear()
    assert "委譲先: なし" in lanes()


def test_lane_names_the_listed_worker_after_its_conversation_changes(
    case: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, notes = case
    add_child("a2-lane", None, status="running", label="lane-01の担当")
    with agents_db.connect() as connection:
        for conversation in ("conversation-1", "conversation-2"):
            agents_db.update(connection, "a2-lane", conv_id=conversation)
    hold_leases(monkeypatch, {"20261207-100200-001.md": "conversation-1", "20261207-100300-001.md": "conversation-2"})
    _answer(monkeypatch, json.dumps({"sessions": [{"session_id": "a2-lane", "status": "running"}]}))

    def lanes() -> str:
        return _parts(boot_state.text(directory, notes, "sup-session-1", now=_NOW))["レーン"]

    running = lanes()
    assert "委譲先: a2-lane\n" in running and "send-message" not in running
    _answer(monkeypatch, json.dumps({"sessions": []}))
    assert "担当一覧にないa2-laneは`atk agents send-message`" in lanes()
    _answer(monkeypatch, "接続できない", returncode=1)
    unread = lanes()
    assert "委譲先: a2-lane\n" in unread and "send-message" not in unread


def test_same_lane_labels_of_two_repositories_are_told_apart(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    rows = []
    for index, repository in enumerate(("dotfiles", "glatasks")):
        agent_id = f"a2-0d1e2f3{index}"
        cwd = str(tmp_path / repository / ".claude" / "worktrees" / "process-wi-lane-51")
        rows.append({"session_id": agent_id, "label": "lane-51-exec", "cwd": cwd, "status": "running"})
        agent_rows.start(agent_id, orchestrator)
        with agents_db.connect() as connection:
            agents_db.update(connection, agent_id, row={"turn_seq": 1, "label": "lane-51-exec", "cwd": cwd})
        ops.end(agent_id)
    _answer(monkeypatch, json.dumps({"sessions": rows}))
    listed = _parts(boot_state.text(tmp_path / "supervisor", tmp_path, "sup-session-1", now=_NOW))["担当"]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    ends = ops.sent[0][1].splitlines()
    for row, repository in zip(rows, ("dotfiles", "glatasks"), strict=True):
        name = f"{repository} lane-51-exec"
        assert f"- {name}: {row['session_id']}（running）" in listed
        [end] = [line for line in ends if f"担当 {row['session_id']} のターンが終わった" in line]
        assert name in end
