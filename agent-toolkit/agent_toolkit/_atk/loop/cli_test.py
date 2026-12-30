from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import types
from unittest import mock

import pytest

from agent_toolkit._atk import config, config_resolution, help_text, launch_admission_port, payg_launch, place
from agent_toolkit._atk.loop import cli, host_status, orchestrator_status, repository_counts, runner
from agent_toolkit._atk.loop_state import place_status, service, state_file
from agent_toolkit._atk.wi import entry_index, frontmatter
from agent_toolkit._common import display_time, status_reader, stop_reasons
from agent_toolkit._testing.launch_stops_support import LaunchStops
from agent_toolkit._testing.wi_entry_files import write_awi

_START = "atk wi process-loop runで起動する"


def _status(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    running: bool,
    answers: dict[str, bool | None],
    names: dict[str, str] | None = None,
) -> list[tuple[str, ...]]:
    asked: list[tuple[str, ...]] = []

    def query(hosts: tuple[str, ...], **_options: float) -> dict[str, place_status.Answer]:
        asked.append(tuple(hosts))
        given = {host: None if answers[host] is None else (names or {}).get(host, host) for host in hosts}
        return {host: place_status.Answer(answers[host], name, "Linux" if name else None) for host, name in given.items()}

    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(service, "status_line", lambda: None)
    monkeypatch.setattr(place, "current", lambda: place.Place("circe", "eco", "Linux"))
    monkeypatch.setattr(state_file, "is_running", lambda _directory: running)
    monkeypatch.setattr(state_file, "read_heartbeat", lambda _directory: {"pid": 4242})
    monkeypatch.setattr(
        config, "resolve_mutable_setting", lambda key: json.dumps(list(answers)) if key == "remote_hosts" else ""
    )
    monkeypatch.setattr(place_status, "query_running", query)
    return asked


@pytest.mark.parametrize(
    ("running", "answers", "expected"),
    [
        (True, {"aki@euryale": True, "stheno": None}, "aki@euryale 稼働中、stheno 応答なし（稼働は不明）"),
        (False, {"stheno": None, "euryale": True}, "stheno 応答なし（稼働は不明）、euryale 稼働中"),
        (False, {"euryale": False, "stheno": None}, "euryale 停止、stheno 応答なし（稼働は不明）"),
        (True, {"euryale": False}, "euryale 停止"),
        (False, {"euryale": False}, f"euryale 停止。どの場所でも動いていない（{_START}）"),
        (False, {}, "remote_hostsが空のため、稼働を確かめていない"),
    ],
)
def test_status_shows_every_place(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    running: bool,
    answers: dict[str, bool | None],
    expected: str,
) -> None:
    _status(tmp_path, monkeypatch, running=running, answers=answers)
    cli.print_status()
    here, others = capsys.readouterr().out.splitlines()[:2]
    local = "稼働中（このホスト eco@circe、PID 4242）" if running else "このホスト（eco@circe）では停止"
    assert here == f"スーパーバイザー: {local}"
    assert others == f"別の場所のスーパーバイザー: {expected}"


def test_local_status_does_not_connect_to_remote_hosts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = _status(tmp_path, monkeypatch, running=False, answers={"euryale": True})
    cli.print_status(local=True)
    assert "別の場所" not in capsys.readouterr().out and not asked


@pytest.mark.parametrize(("session", "shown"), [("orch-1", True), ("orch-0", False)])
def test_status_shows_an_unfulfilled_handoff_request(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], session: str, shown: bool
) -> None:
    _status(tmp_path, monkeypatch, running=True, answers={})
    monkeypatch.setattr(state_file, "read", lambda _directory: _ORCHESTRATOR)
    monkeypatch.setattr(orchestrator_status, "session_state", lambda _state: ("running", {"status": "running"}))
    (tmp_path / "handoff.json").write_text(json.dumps({"session_id": session, "at": 1_800_000_000.0}), encoding="utf-8")
    cli.print_status(local=True)
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("交代の求め: ")]
    assert len(lines) == shown
    assert not shown or (display_time.format_display_time(1_800_000_000.0) in lines[0] and "未成立" in lines[0])


def test_json_status_lists_every_place(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = _status(tmp_path, monkeypatch, running=True, answers={"euryale": True, "stheno": None, "helios": False})
    monkeypatch.setattr(host_status, "collect", lambda *_args: {"lanes": 1})
    local = {"place": "eco@circe", "local": True, "state": "running"}
    arguments = argparse.Namespace(at=0.0, previous=None, local=True)
    cli.print_status_json(tmp_path, arguments)
    assert json.loads(capsys.readouterr().out) == {"lanes": 1, "places": [local]} and not asked

    monkeypatch.setattr(repository_counts, "repositories", lambda *_args: [{"name": "repo", "summary": "未割当0件"}])
    monkeypatch.setattr(cli.config_usage_view, "stage_models_view", list)
    cli.print_status_json(tmp_path, argparse.Namespace(at=None, previous=None, local=True))
    assert json.loads(capsys.readouterr().out)["repositories"] == [{"name": "repo", "summary": "未割当0件"}]

    arguments.local = False
    cli.print_status_json(tmp_path, arguments)
    assert json.loads(capsys.readouterr().out)["places"] == [
        local,
        {"place": "euryale", "local": False, "state": "running", "remote_host": "euryale"},
        {"place": "stheno", "local": False, "state": "unanswered", "remote_host": "stheno"},
        {"place": "helios", "local": False, "state": "stopped", "remote_host": "helios"},
    ]


def test_json_status_does_not_parse_unchanged_items_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = tmp_path / "notes"
    paths = [write_awi(notes, f"20261207-10000{index}-001.md", state="adopted") for index in range(5)]
    for path in paths:
        os.utime(path, (1_796_640_000, 1_796_640_000))
    supervisor = tmp_path / "supervisor"
    supervisor.mkdir()
    _status(supervisor, monkeypatch, running=False, answers={})
    monkeypatch.setattr(entry_index, "default_cache_path", lambda: tmp_path / "wi-entry-index.json")
    monkeypatch.setattr(cli.config_usage_view, "stage_models_view", list)
    arguments = argparse.Namespace(at=None, previous=None, local=True)

    def parsed() -> int:
        with mock.patch.object(frontmatter, "parse_frontmatter", wraps=frontmatter.parse_frontmatter) as parser:
            cli.print_status_json(notes, arguments)
            assert json.loads(capsys.readouterr().out)["repositories"] == []
        return parser.call_count

    assert parsed() == 5
    assert parsed() == 0
    paths[0].write_text(paths[0].read_text(encoding="utf-8") + "追記\n", encoding="utf-8")
    os.utime(paths[0], (1_796_640_001, 1_796_640_001))
    assert parsed() == 1


def test_a_place_behind_an_ssh_alias_is_named_as_an_address(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    names = {"ms@circe-wsl": "ms@circe", "aki@euryale": "aki@euryale"}
    _status(tmp_path, monkeypatch, running=True, answers={"ms@circe-wsl": True, "aki@euryale": True}, names=names)
    cli.print_status()
    assert "ms@circe（接続先 ms@circe-wsl） 稼働中、aki@euryale 稼働中" in capsys.readouterr().out
    monkeypatch.setattr(host_status, "collect", lambda *_args: {})
    cli.print_status_json(tmp_path, argparse.Namespace(at=0.0, previous=None, local=False))
    shown = json.loads(capsys.readouterr().out)["places"][1]
    assert shown == {"place": "ms@circe", "local": False, "state": "running", "remote_host": "ms@circe-wsl"}
    assert place.addressed(shown["place"], place.Place("circe", "ms", "Linux"))
    assert not place.addressed(shown["remote_host"], place.Place("circe", "ms", "Linux"))


_ORCHESTRATOR = {"orchestrator": "orch-1", "generation": 344}


def _limit_claude(monkeypatch: pytest.MonkeyPatch, *, waits: bool) -> None:
    table = LaunchStops()
    table.stops = []
    table.record_connection(
        stop_reasons.ConnectionStop("claude", "subscription", "usage_limit:five_hour", 1_800_000_000.0, 1.0, waits=waits)
    )
    monkeypatch.setattr(config_resolution, "stage_model_candidates", lambda *_args: ("claude:opus/medium", "user"))
    monkeypatch.setattr(payg_launch, "available", lambda *_args: False)
    shown = types.SimpleNamespace(
        evaluate=lambda _stage, **_options: table.admissions(1.0),
        connection_stops=lambda _stage, _now: table.connection_stops(1.0),
    )
    monkeypatch.setattr(launch_admission_port, "admissions", lambda: shown)


@pytest.mark.parametrize(
    ("state", "status", "expected"),
    [
        (
            {
                **_ORCHESTRATOR,
                "supervisor_id": "supervisor-1",
                "pending_handoff": {"reason": "停止"},
                "limited": "claude",
            },
            "failed",
            [
                "動いていない",
                "利用上限・残高不足で使える候補が無い",
                "claude: 利用上限（five_hour）",
                "最も早い解除の見込み",
                "理由が消え次第、起動を試す",
                "直前のセッション: orch-1",
            ],
        ),
        (
            {**_ORCHESTRATOR, "pending_handoff": {"predecessor": "orch-1", "reason": "コンテキスト上限"}},
            "completed",
            ["動いていない", "交代の途中（理由: コンテキスト上限）"],
        ),
        (_ORCHESTRATOR, "failed", ["動いていない（セッションの状態: failed。後任の起動の見込みは記録から示せない）"]),
        (_ORCHESTRATOR, "running", ["orch-1（第344世代）、動作中"]),
        (_ORCHESTRATOR, "completed", ["orch-1（第344世代）、ターンの区切りで待機中"]),
        (_ORCHESTRATOR, None, ["orch-1（第344世代）、待機中", "登録に無い"]),
        (_ORCHESTRATOR, "照会できない", ["セッションの状態を照会できない"]),
    ],
    ids=["ended-with-usage-wait", "handoff", "ended-without-wait", "running", "idle", "released", "unreachable"],
)
def test_orchestrator_line_tells_whether_it_runs_and_when_the_next_launch_is(
    state: dict[str, object], status: str | None, expected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    if "limited" in state:
        _limit_claude(monkeypatch, waits=False)
    line = cli.orchestrator_line(state, status)
    assert all(part in line for part in expected), line
    if "動いていない" not in expected[0]:
        assert "動いていない" not in line


def test_status_shows_when_a_waiting_orchestrator_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    error = {
        "type": "usage_limit",
        "limit_type": "seven_day",
        "resets_at": "2026-12-21T14:00:00+09:00",
        "payg_check_at": "2026-12-18T15:05:00+09:00",
    }
    value = {"status": "running", "api_error": error}
    snapshot = status_reader.SessionSnapshot()
    snapshot.sessions["orch-1"] = value
    monkeypatch.setattr(orchestrator_status.status_reader, "load_root", lambda _owner, *, agents: snapshot)
    status, entry = orchestrator_status.session_state({**_ORCHESTRATOR, "supervisor_id": "supervisor-1"})
    assert entry is not None
    line = cli.orchestrator_line(_ORCHESTRATOR, status, orchestrator_status.usage_wait(entry))
    resets_at, check_at = (display_time.format_display_iso(error[key]) for key in ("resets_at", "payg_check_at"))
    assert f"解除待ち（seven_day、解除予定 {resets_at}、{check_at}に従量課金" in line
    assert "ターンを実行中" not in line


@pytest.mark.parametrize("wait", [{}, {"failure_pause_until": 1_800_000_000.0}], ids=["idle", "paused"])
def test_status_of_a_stopped_supervisor_promises_no_next_launch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], wait: dict[str, float]
) -> None:
    _status(tmp_path, monkeypatch, running=False, answers={})
    monkeypatch.setattr(state_file, "read", lambda _directory: {**_ORCHESTRATOR, **wait})
    monkeypatch.setattr(orchestrator_status, "session_state", lambda _state: ("completed", {"status": "completed"}))
    (tmp_path / "stopped.json").write_text(
        json.dumps({"at": 1, "detail": "起動できない", "resume_at": 1_800_000_000.0}), encoding="utf-8"
    )

    cli.print_status(local=True)

    output = capsys.readouterr().out
    assert "オーケストレーター: 動いていない（スーパーバイザーが停止中）。直前のセッション: orch-1（第344世代）" in output
    assert not any(promise in output for promise in ("に再び試す", "再開する", "休止中"))


@pytest.mark.parametrize("running", [True, False])
def test_status_promises_a_handoff_and_an_audit_only_while_supervised(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], running: bool
) -> None:
    _status(tmp_path, monkeypatch, running=running, answers={})
    audit = {"audit_started_at": 1_800_000_000.0, "audit_failure_count": 1}
    monkeypatch.setattr(state_file, "read", lambda _directory: {**_ORCHESTRATOR, **audit})
    monkeypatch.setattr(orchestrator_status, "session_state", lambda _state: ("completed", {"status": "completed"}))
    (tmp_path / "handoff.json").write_text(json.dumps({"session_id": "orch-1", "at": 1_800_000_000.0}), encoding="utf-8")

    cli.print_status(local=True)

    output = capsys.readouterr().out
    assert "交代の求め: " in output and "監査役: " in output and "失敗 1件" in output
    assert ("後任を起動する" in output, "次の試行" in output) == (running, running)


@pytest.mark.parametrize("running", [True, False])
def test_status_shows_an_accepted_stop_until_the_supervisor_stops(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], running: bool
) -> None:
    _status(tmp_path, monkeypatch, running=running, answers={})
    (tmp_path / "stop.json").write_text(json.dumps({"at": 1_800_000_000.0}), encoding="utf-8")

    cli.print_status(local=True)

    line = f"停止の求め: {display_time.format_display_time(1_800_000_000.0)}に受け付け、まだ止まっていない"
    assert (line in capsys.readouterr().out) is running


def test_status_shows_the_launch_wait_of_an_ended_orchestrator(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(state_file, "is_running", lambda _directory: True)
    monkeypatch.setattr(state_file, "read_heartbeat", lambda _directory: {"pid": 1})
    waiting = {**_ORCHESTRATOR, "supervisor_id": "supervisor-1", "pending_handoff": {"reason": "利用上限"}}
    monkeypatch.setattr(state_file, "read", lambda _directory: waiting)
    _limit_claude(monkeypatch, waits=True)
    monkeypatch.setattr(cli, "claude_guard_line", lambda _now: "")
    monkeypatch.setattr(cli.config_usage_view, "blocked_stage_lines", list)
    monkeypatch.setattr(service, "status_line", lambda: None)
    monkeypatch.setattr(
        orchestrator_status,
        "session_state",
        lambda state: ("failed", {"status": "failed"}) if state.get("orchestrator") == "orch-1" else (None, None),
    )
    cli.print_status()
    (line,) = [line for line in capsys.readouterr().out.splitlines() if line.startswith("オーケストレーター:")]
    assert line.startswith("オーケストレーター: 動いていない（利用上限の解除待ち（")


@pytest.mark.parametrize(("state", "label"), [("stopped", "停止"), ("unknown", "応答なし"), ("running", None)])
def test_publisher_status(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str,
    label: str | None,
) -> None:
    from agent_toolkit._atk import config_settings, publisher  # noqa: PLC0415
    from agent_toolkit._testing import wi_entry_files  # noqa: PLC0415

    answers = {"dev@peer": None if state == "unknown" else state == "running"}
    asked = _status(tmp_path, monkeypatch, running=True, answers=answers)
    repo = "github.com/example/project"
    owner = publisher.Publisher("peer", "dev", "Linux")
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {repo: {"process_loop": False}})
    monkeypatch.setattr(publisher, "get_publisher", lambda _repo: owner)
    monkeypatch.setattr(config_settings, "resolve_configured_repositories", lambda **_kwargs: ())
    monkeypatch.setattr(cli.config_usage_view, "stage_models_view", list)
    for index, kind in enumerate(("inbox", "inbox", "adopted")):
        wi_entry_files.entry_path(tmp_path, f"20261201-120000-00{index + 1}.md").write_text(
            f"---\ntype: awi\nstate: {kind}\ntarget_repo: {repo}\nmerge_branch: example\n---\n\n# Changes\n", encoding="utf-8"
        )
    cli.print_status(tmp_path)
    text = capsys.readouterr().out
    assert asked == [("dev@peer",)]
    asked.clear()
    with mock.patch.object(entry_index.EntryIndex, "scan", autospec=True, side_effect=entry_index.EntryIndex.scan) as scan:
        cli.print_status_json(tmp_path, argparse.Namespace(at=None, local=False))
    status = json.loads(capsys.readouterr().out)
    assert asked == [("dev@peer",)]
    assert scan.call_count == 1
    assert status["publisher_notices"] == [line for line in text.splitlines() if f"publisher {owner}" in line]
    command = f"atk config repos set {repo} --publisher here"
    if label is None:
        assert command not in text
    else:
        assert f"publisher {owner} {label}" in text and "取り込み待ち 2件" in text and command in text


def test_publisher_status_groups_repositories_by_owner_and_state(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_toolkit._atk import config_settings, publisher, publisher_gate  # noqa: PLC0415
    from agent_toolkit._atk.loop import publisher_status, snapshot  # noqa: PLC0415
    from agent_toolkit._testing import wi_entry_files  # noqa: PLC0415

    owner_unknown = publisher.Publisher("scorpionfish04", "shimoyama", "Linux")
    owner_stopped = publisher.Publisher("circe", "eco", "Linux")
    owner_running = publisher.Publisher("euryale", "aki", "Linux")
    repos = {
        "10.230.22.47/aiinfra/ansible": owner_unknown,
        "github.com/ak110/dotfiles": owner_unknown,
        "github.com/ak110/pyfltr": owner_unknown,
        "github.com/ak110/glatasks": owner_stopped,
        "github.com/ak110/smpr": owner_running,
    }
    states = {
        owner_unknown: "unknown",
        owner_stopped: "stopped",
        owner_running: "running",
    }
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {name: {} for name in repos})
    monkeypatch.setattr(publisher, "get_publisher", lambda name: repos[name])
    monkeypatch.setattr(publisher_gate, "publisher_state", lambda owner, _remotes: states[owner])
    for index, target in enumerate(("github.com/ak110/dotfiles", "github.com/ak110/dotfiles", "github.com/ak110/glatasks")):
        wi_entry_files.entry_path(tmp_path, f"20261221-120000-00{index + 1}.md").write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: {target}\nmerge_branch: feat/x\n---\n\n# Changes\n",
            encoding="utf-8",
        )

    notices = publisher_status.notices(lambda: snapshot.scan_entries(tmp_path), [])

    assert len(notices) == 2
    grouped, single = notices
    assert f"publisher {owner_unknown} 応答なし（稼働は不明）（3件）" in grouped
    assert "10.230.22.47/aiinfra/ansible（取り込み待ち 0件）" in grouped
    assert "github.com/ak110/dotfiles（取り込み待ち 2件）" in grouped
    assert "github.com/ak110/pyfltr（取り込み待ち 0件）" in grouped
    for name in ("10.230.22.47/aiinfra/ansible", "github.com/ak110/dotfiles", "github.com/ak110/pyfltr"):
        assert f"atk config repos set {name} --publisher here" in grouped
    assert single.startswith("github.com/ak110/glatasks: ")
    assert f"publisher {owner_stopped} 停止、取り込み待ち 1件。" in single
    assert "atk config repos set github.com/ak110/glatasks --publisher here" in single
    assert all("smpr" not in line for line in notices)


def test_help_names_only_existing_subcommands() -> None:
    text = help_text.HELP["atk wi process-loop"]["description"]
    named = set(re.findall(r"（([a-z-]+)(?: [a-z]+)?）", text))
    assert named and {f"atk wi process-loop {name}" for name in named} <= set(help_text.HELP)
