"""`atk wi process-loop status`の稼働の行が、確かめた範囲と稼働先のホストを示すことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._atk import config
from agent_toolkit._atk.loop import cli, runner, service, state_file
from agent_toolkit._atk.serve import process_loop_remote
from agent_toolkit._atk.wi import lease

_START = "atk wi process-loop runで起動する"


def _status_line(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    local: bool,
    hosts: list[str],
    answers: dict[str, bool | None],
) -> tuple[str, list[tuple[str, ...]]]:
    """手元の稼働とremote_hostsの照会の応答を与え、statusの稼働の行と照会したホストを返す。  pyfltr: allow-comment"""
    asked: list[tuple[str, ...]] = []

    def query(names: tuple[str, ...]) -> dict[str, bool | None]:
        asked.append(tuple(names))
        return {name: answers[name] for name in names}

    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(service, "status_line", lambda: None)
    monkeypatch.setattr(lease, "host_name", lambda: "circe")
    monkeypatch.setattr(state_file, "is_running", lambda _directory: local)
    monkeypatch.setattr(state_file, "read_heartbeat", lambda _directory: {"pid": 4242})
    monkeypatch.setattr(config, "resolve_mutable_setting", lambda key: json.dumps(hosts) if key == "remote_hosts" else "")
    monkeypatch.setattr(process_loop_remote, "query_running", query)
    cli.print_status()
    return capsys.readouterr().out.splitlines()[0], asked


def test_running_here_names_this_host_without_asking_others(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    line, asked = _status_line(tmp_path, monkeypatch, capsys, local=True, hosts=["euryale"], answers={"euryale": True})
    assert line == "スーパーバイザー: 稼働中（このホスト circe、PID 4242）"
    assert not asked


def test_supervisor_on_a_remote_host_is_named_without_the_start_hint(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    line, asked = _status_line(
        tmp_path, monkeypatch, capsys, local=False, hosts=["stheno", "euryale"], answers={"stheno": None, "euryale": True}
    )
    assert line == "スーパーバイザー: このホスト（circe）では停止。euryaleで稼働中"
    assert asked == [("stheno", "euryale")]


@pytest.mark.parametrize(
    ("hosts", "answers", "expected"),
    [
        ([], {}, "このホスト（circe）では停止。remote_hostsが空のため、他のホストの稼働は確かめていない"),
        (
            ["euryale", "stheno"],
            {"euryale": False, "stheno": None},
            "このホスト（circe）では停止。sthenoは応答せず、稼働を確かめていない",
        ),
    ],
)
def test_unconfirmed_hosts_limit_the_stop_to_this_host_without_the_start_hint(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    hosts: list[str],
    answers: dict[str, bool | None],
    expected: str,
) -> None:
    line, _ = _status_line(tmp_path, monkeypatch, capsys, local=False, hosts=hosts, answers=answers)
    assert line == f"スーパーバイザー: {expected}"
    assert _START not in line


def test_start_hint_only_when_every_remote_host_answered_stopped(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    line, _ = _status_line(tmp_path, monkeypatch, capsys, local=False, hosts=["euryale"], answers={"euryale": False})
    assert line == f"スーパーバイザー: このホスト（circe）では停止。remote_hosts（euryale）でも停止（{_START}）"


_ORCHESTRATOR = {"orchestrator": "orch-1", "generation": 344}


@pytest.mark.parametrize(
    ("state", "status", "expected"),
    [
        (
            {
                **_ORCHESTRATOR,
                "launch_wait_until": 1_800_000_000.0,
                "launch_wait_engines": ["claude"],
                "launch_wait_candidates": [],
            },
            "failed",
            [
                "動いていない",
                "利用上限・ペース保護で使える候補が無い",
                "claude",
                "に起動を試す",
                "他の候補と従量課金を5分ごとに再確認",
                "直前の会話: orch-1",
            ],
        ),
        (
            {**_ORCHESTRATOR, "pending_handoff": {"predecessor": "orch-1", "reason": "コンテキスト上限"}},
            "completed",
            ["動いていない", "交代の途中（理由: コンテキスト上限）"],
        ),
        (_ORCHESTRATOR, "failed", ["動いていない（会話の状態: failed。後任の起動の見込みは記録から示せない）"]),
        (_ORCHESTRATOR, "running", ["orch-1（第344世代）、動作中"]),
        (_ORCHESTRATOR, "completed", ["orch-1（第344世代）、turnの区切りで待機中"]),
        (_ORCHESTRATOR, None, ["動いていない", "登録に無い", "直前の会話: orch-1"]),
        (_ORCHESTRATOR, "照会できない", ["会話の状態を照会できない"]),
    ],
    ids=["ended-with-usage-wait", "handoff", "ended-without-wait", "running", "idle", "released", "unreachable"],
)
def test_orchestrator_line_tells_whether_it_runs_and_when_the_next_launch_is(
    state: dict[str, object], status: str | None, expected: list[str]
) -> None:
    line = cli.orchestrator_line(state, status)
    assert all(part in line for part in expected), line
    if "動いていない" not in expected[0]:
        assert "動いていない" not in line


def test_status_shows_the_launch_wait_of_an_ended_orchestrator(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(state_file, "is_running", lambda _directory: True)
    monkeypatch.setattr(state_file, "read_heartbeat", lambda _directory: {"pid": 1})
    monkeypatch.setattr(state_file, "read", lambda _directory: {**_ORCHESTRATOR, "usage_limit_until": 1_800_000_000.0})
    monkeypatch.setattr(service, "status_line", lambda: None)
    monkeypatch.setattr(cli, "_session_status", lambda session_id: "failed" if session_id == "orch-1" else None)
    cli.print_status()
    (line,) = [line for line in capsys.readouterr().out.splitlines() if line.startswith("オーケストレーター:")]
    assert line.startswith("オーケストレーター: 動いていない（利用上限の解除待ち（")
