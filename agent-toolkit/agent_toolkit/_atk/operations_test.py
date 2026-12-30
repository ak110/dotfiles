from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from agent_toolkit._atk import config_settings, operations
from agent_toolkit._testing.config_support import _main


def test_incremental_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(operations.state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(operations.config_settings, "load_config_strict", dict)
    monkeypatch.setattr(operations.shutil, "which", lambda _: "journalctl")
    monkeypatch.setattr(operations, "_journal_available", lambda _: True)
    monkeypatch.setattr(operations.time, "time", lambda: 100000)
    commands = []

    def read(argv):
        commands.append(argv)
        filters = argv[2 : argv.index("--since")]
        if filters == ["-u", "atk-process-loop.service"]:
            source = "loop"
        else:
            assert filters == [
                "_SYSTEMD_USER_UNIT=atk-serve.service",
                "+",
                "USER_UNIT=atk-serve.service",
                "+",
                "SYSLOG_IDENTIFIER=atk-serve-setup",
            ]
            source = "serve"
        return "\n".join(
            json.dumps({"__REALTIME_TIMESTAMP": str(stamp * 1000000), "PRIORITY": "3", "MESSAGE": cause})
            for stamp, cause in [(13000, "old"), (99000, "read error"), (99001, "read error"), (99002, source)]
        )

    monkeypatch.setattr(operations, "_run", read)
    assert _main(tmp_path, "ops", "check") == 0
    results = json.loads(capsys.readouterr().out)
    assert len(results) == 6
    assert [[item["cause"] for item in row["candidates"]] for row in results[:2]] == [
        ["read error", "loop"],
        ["read error", "serve"],
    ]
    assert results[0]["candidates"][:1] == [
        {"kind": "error", "cause": "read error", "count": 2, "first": operations._iso(99000), "last": operations._iso(99001)}
    ]
    assert all("--since" in args and "@13600.000000" in args for args in commands)
    assert _main(tmp_path, "ops", "check") == 0
    assert not any(row["candidates"] for row in json.loads(capsys.readouterr().out))


def test_registered_source_retry_and_repeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sources: list[config_settings.OpsSource] = [{"name": "app", "repo": "example.org/team/app", "argv": ["reader", "{since}"]}]
    assert config_settings.parse_ops_sources(json.dumps(sources)) == sources
    with pytest.raises(ValueError):
        config_settings.parse_ops_sources(json.dumps(sources * 2))
    monkeypatch.setattr(operations, "_journal_available", lambda _: False)
    args = []

    def read(argv):
        args.append(argv)
        if len(args) < 3:
            raise OSError
        return "\n".join(json.dumps({"time": operations._iso(ts), "priority": 4, "message": "retry"}) for ts in [99000, 99001])

    monkeypatch.setattr(operations, "_run", read)
    for i in (1, 2):
        assert operations.check(tmp_path, sources, 100000 + i)[-1]["failures"] == i
    row = operations.check(tmp_path, sources, 100003)[-1]
    assert row["repo"] == sources[0]["repo"]
    assert row["candidates"][0]["count"] == 2
    assert args[0] == args[1] == args[2]


def test_failed_source_shows_the_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "_journal_available", lambda _: False)
    command = "import sys; sys.exit('接続を拒否された password=himitsu-no-atai')"
    source: config_settings.OpsSource = {"name": "app", "repo": "example.org/team/app", "argv": [sys.executable, "-c", command]}
    row = operations.check(tmp_path, [source], 100000)[-1]
    assert row["status"] == "失敗"
    assert "接続を拒否された" in row.get("error", "") and "himitsu" not in row.get("error", "")


@pytest.mark.parametrize(
    ("command", "cause"),
    [
        ("import urllib.request; urllib.request.urlopen('http://127.0.0.1:1')", "refused"),
        (
            "def a(): raise ConnectionError('host refused the connection')\ndef b(): a()\ndef c(): b()\ndef d(): c()\nd()",
            "host refused the connection",
        ),
        (
            "import sys\nfor i in range(6): print(f'Warning: Permanently added host{i} (ED25519) to the list of known hosts.'"
            " + ' ' + 'x' * 80, file=sys.stderr)\nsys.exit('fatal: Permission denied password=himitsu-no-atai')",
            "fatal: Permission denied",
        ),
    ],
    ids=["connection-refused", "nested-traceback", "warnings-first"],
)
def test_reason_at_the_end_of_long_stderr_is_shown(tmp_path, monkeypatch, command, cause):
    monkeypatch.setattr(operations, "_journal_available", lambda _: False)
    script = tmp_path / "source.py"
    script.write_text(command, encoding="utf-8")
    source: config_settings.OpsSource = {"name": "app", "repo": "example.org/team/app", "argv": [sys.executable, str(script)]}
    error = operations.check(tmp_path, [source], 100000)[-1].get("error", "")
    assert cause in error and "himitsu" not in error


def test_broken_config_guides_to_the_config_file(tmp_path, capsys):
    path = config_settings.config_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", encoding="utf-8")
    assert _main(tmp_path, "ops", "check") == 1
    action = capsys.readouterr().err.partition("次の操作: ")[2]
    assert str(path) in action and "ops_sources" not in action


def test_rotated_log_and_single_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(operations, "_journal_available", lambda _: False)
    log = tmp_path / "agents-server.log"
    stamp = operations.datetime.datetime.fromtimestamp(99000).isoformat(sep=" ", timespec="milliseconds").replace(".", ",")
    log.write_text(f"{stamp} WARNING app retry\n{stamp} ERROR app exit\n", encoding="utf-8")
    assert len(operations.check(tmp_path, [], 100000)[2]["candidates"]) == 1
    assert not operations.check(tmp_path, [], 100001)[2]["candidates"]
    log.rename(tmp_path / "agents-server.log.1")
    stamp = operations.datetime.datetime.fromtimestamp(100002).isoformat(sep=" ", timespec="milliseconds").replace(".", ",")
    log.write_text(f"{stamp} ERROR app abort\n", encoding="utf-8")
    assert operations.check(tmp_path, [], 100003)[2]["candidates"][0]["cause"] == "ERROR app abort"


@pytest.mark.parametrize("name", ["process-loop", "serve"])
def test_missing_service_has_no_journal(name, monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda _: True)
    monkeypatch.setattr(operations.shutil, "which", lambda _: "journalctl")
    for state in ["not-found", "loaded"]:
        monkeypatch.setattr(operations, "_run", lambda argv, state=state: f"LoadState={state}\n")
        assert operations._journal_available(name) == (state == "loaded")


def test_failure_of_stopped_service_is_reported(tmp_path, monkeypatch):
    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda path: path == Path("/run/systemd/system") or exists(path))
    monkeypatch.setattr(operations.shutil, "which", lambda _: "journalctl")
    failure = "atk-process-loop.service: Main process exited, code=exited, status=1/FAILURE"

    def read(argv):
        if argv[0] == "systemctl":
            loaded = "loaded" if argv[-1] == "atk-process-loop.service" else "not-found"
            state = {"ActiveState": "failed", "LoadState": loaded}
            return "".join(f"{key}={value}\n" for key, value in state.items() if f"--property={key}" in argv)
        return json.dumps({"__REALTIME_TIMESTAMP": "99000000000", "PRIORITY": "4", "MESSAGE": failure})

    monkeypatch.setattr(operations, "_run", read)
    loop, serve = operations.check(tmp_path, [], 100000)[:2]
    assert (loop["status"], [item["kind"] for item in loop["candidates"]]) == ("ok", ["error"])
    assert serve["status"] == "対象外"


def test_update_log_uses_record_time_and_resumes_after_partial_line(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "_journal_available", lambda _: False)
    log = tmp_path / "update-dotfiles.log"
    stamp = operations.datetime.datetime.fromtimestamp(99000).isoformat(sep=" ", timespec="milliseconds").replace(".", ",")
    log.write_text(f"{stamp} run=a ERROR old\n{stamp} run=b ERROR partial", encoding="utf-8")
    first = operations.check(tmp_path, [], 100000)[3]["candidates"]
    assert [row["first"] for row in first] == [operations._iso(99000)]
    with log.open("a", encoding="utf-8") as stream:
        stream.write(f"\n{stamp} run=b INFO next\n")
    second = operations.check(tmp_path, [], 100001)[3]["candidates"]
    assert [row["cause"] for row in second] == ["ERROR partial"]
    assert not operations.check(tmp_path, [], 100002)[3]["candidates"]


def test_explicit_levels_and_failure_counts(tmp_path, monkeypatch):
    stamp = operations.datetime.datetime.fromtimestamp(99000).isoformat(sep=" ", timespec="milliseconds").replace(".", ",")
    monkeypatch.setattr(operations, "_journal_available", lambda _: True)
    messages = [f"{stamp} hypercorn.error INFO Running on", f"{stamp} app ERROR warning"]
    journal = "\n".join(
        json.dumps({"__REALTIME_TIMESTAMP": "99000000000", "PRIORITY": "6", "MESSAGE": msg}) for msg in messages
    )
    monkeypatch.setattr(operations, "_run", lambda _: journal)
    (tmp_path / "agents-server.log").write_text(f"{stamp} INFO status=failed\n{stamp} ERROR warning\n", encoding="utf-8")
    summary = "完了: 更新 1 件 / スキップ 2 件 / 失敗 "
    (tmp_path / "update-dotfiles.log").write_text(
        f"{stamp} run=a INFO 確認できない\n{stamp} INFO {summary}0 件\n{stamp} INFO {summary}1 件\n", encoding="utf-8"
    )
    (tmp_path / "sync-report.json").write_text('{"exit_code":1}', encoding="utf-8")
    rows = operations.check(tmp_path, [], 100000)
    assert len(rows[1]["candidates"]) == 1
    assert rows[1]["candidates"][0]["cause"].endswith("app ERROR warning")
    assert [item["cause"] for item in rows[2]["candidates"]] == ["ERROR warning"]
    assert [item["count"] for item in rows[3]["candidates"]] == [1]
    assert rows[4]["candidates"][0]["kind"] == "error"


def test_credits_failure_recovered_by_another_connection_is_not_a_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "_JOURNALS", {})
    failure = "ERROR agent-toolkit.agents-server.cli-turn cli_session_failure session_id={} model=m message={} stderr="
    rejected = "Gemini API: HTTP 402"
    lines = [
        failure.format("recovered", rejected),
        "INFO agent-toolkit.agents-server.mcp agy_credits_recovered session_id=recovered successor=next",
        failure.format("lost", rejected),
        failure.format("recovered", "connection closed"),
    ]
    stamp = "2026-12-30 20:13:20"
    (tmp_path / "agents-server.log").write_text(
        "".join(f"{stamp},00{i} {line}\n" for i, line in enumerate(lines)), encoding="utf-8"
    )
    now = operations.datetime.datetime.fromisoformat(stamp).timestamp() + 60
    row = next(row for row in operations.check(tmp_path, [], now) if row["name"] == "agents-server.log")
    assert [(item["count"], "402" in item["cause"] or "HTTP #" in item["cause"]) for item in row["candidates"]] == [
        (1, True),
        (1, False),
    ]


def test_priority_and_repetition():
    events: list[tuple[float, int, str]] = [(1, 6, "status=failed"), (1, 3, "WARNING"), (1, 6, "異常終了")]
    for level, message in [(4, "retry"), (6, "Scheduled restart job"), (6, "warning")]:
        events.extend([(1, level, message), (301, level, message)])
    events.extend([(1, 4, "late"), (302, 4, "late")])
    assert [item["kind"] for item in operations._candidates(events)] == ["error", "error", "warning", "restart"]


def test_same_cause_with_different_identifiers_is_one_candidate():
    messages = [
        "接続に失敗: session=218d22d9-05b7-4e2f-961e-17aa178b4ef4 log=20261223T043452674144-a.log model=opus[1m] 230秒待った",
        "接続に失敗: session=cd72617a-d294-440b-81d2-6d454118d5ee log=20261223T175648634745-a.log model=opus[1m] 9秒待った",
    ]
    (warning,) = operations._candidates([(float(stamp), 4, text) for stamp, text in enumerate(messages, 1)])
    assert (warning["kind"], warning["count"]) == ("warning", 2)
    assert warning["cause"] == "接続に失敗: session=# log=#-a.log model=opus[1m] #秒待った"


def test_loop_failure_prefix_is_scoped_to_its_journal(monkeypatch, capsys):
    from agent_toolkit._atk.loop import runner

    runner._report_failure("伝言の送信結果を解釈できない")
    error = capsys.readouterr().out.strip()
    journal = "\n".join(
        json.dumps({"MESSAGE": message, "PRIORITY": "6", "__REALTIME_TIMESTAMP": "1000000"})
        for message in (error, f"INFO {error}")
    )
    monkeypatch.setattr(operations, "_run", lambda _: journal)
    assert operations._events("process-loop", [], 0, 2) == [(1.0, 3, error), (1.0, 6, f"INFO {error}")]
    assert not operations._candidates(operations._events("serve", [], 0, 2))
    monkeypatch.setattr(operations, "_run", lambda _: json.dumps({"time": operations._iso(1), "priority": 6, "message": error}))
    assert not operations._candidates(operations._events("app", ["reader"], 0, 2))


def test_process_loop_excludes_powershell_warnings_and_decodes_journal_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(operations, "_journal_available", lambda name: name == "process-loop")
    entries = [
        {
            "__REALTIME_TIMESTAMP": "99000000000",
            "PRIORITY": "4",
            "SYSLOG_IDENTIFIER": "powershell",
            "MESSAGE": "(7.7.1:D:80) [ScriptBlock_Compile_Detail:ExecuteCommand.Create.Warning] Creating",
        },
        {
            "__REALTIME_TIMESTAMP": "99001000000",
            "PRIORITY": "4",
            "SYSLOG_IDENTIFIER": "powershell",
            "MESSAGE": "(7.7.1:D:80) [ScriptBlock_Compile_Detail:ExecuteCommand.Create.Warning] Creating",
        },
        {"__REALTIME_TIMESTAMP": "99002000000", "PRIORITY": "4", "SYSLOG_IDENTIFIER": "powershell", "MESSAGE": None},
        {"__REALTIME_TIMESTAMP": "99003000000", "PRIORITY": "4", "SYSLOG_IDENTIFIER": "powershell", "MESSAGE": None},
        {
            "__REALTIME_TIMESTAMP": "99004000000",
            "PRIORITY": "4",
            "SYSLOG_IDENTIFIER": "powershell",
            "MESSAGE": "(7.7.1:E:80) [Command_Health:ExecutePipeline.Exception.Warning] Error Message = System error.",
        },
        {
            "__REALTIME_TIMESTAMP": "99005000000",
            "PRIORITY": "4",
            "SYSLOG_IDENTIFIER": "powershell",
            "MESSAGE": "(7.7.1:E:80) [Command_Health:ExecutePipeline.Exception.Warning] Error Message = System error.",
        },
        {
            "__REALTIME_TIMESTAMP": "99006000000",
            "PRIORITY": "3",
            "SYSLOG_IDENTIFIER": "atk-process-loop",
            "MESSAGE": list("同期失敗".encode()),
        },
        {
            "__REALTIME_TIMESTAMP": "99007000000",
            "PRIORITY": "4",
            "SYSLOG_IDENTIFIER": "atk-process-loop",
            "MESSAGE": "loop retry",
        },
        {
            "__REALTIME_TIMESTAMP": "99008000000",
            "PRIORITY": "4",
            "SYSLOG_IDENTIFIER": "atk-process-loop",
            "MESSAGE": "loop retry",
        },
        {"__REALTIME_TIMESTAMP": "99009000000", "PRIORITY": "3", "SYSLOG_IDENTIFIER": "atk-process-loop", "MESSAGE": None},
    ]
    journal = "\n".join(json.dumps(item) for item in entries)
    monkeypatch.setattr(operations, "_run", lambda _: journal)
    candidates = operations.check(tmp_path, [], 100000)[0]["candidates"]
    causes = {item["cause"]: item["kind"] for item in candidates}
    assert causes == {
        "同期失敗": "error",
        "loop retry": "warning",
        "atk-process-loop: (MESSAGEなし)": "error",
    }
    assert "None" not in causes
    assert not any("ScriptBlock_Compile_Detail" in cause or "Command_Health" in cause for cause in causes)


def test_serve_error_with_details_is_one_candidate_before_and_after_severity_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "_journal_available", lambda _: True)
    messages = [
        "2026-12-23 09:00:00,000 hypercorn.error ERROR 要求を処理できない",
        "Traceback (most recent call last):",
        "ValueError: 要求の失敗",
        "失敗: 同期できない",
    ]
    results = []
    for priority in ("6", "3"):
        journal = "\n".join(
            json.dumps(
                {
                    "__REALTIME_TIMESTAMP": "99000000000",
                    "PRIORITY": priority,
                    "MESSAGE": message,
                    "SYSLOG_IDENTIFIER": "atk-serve",
                    "_TRANSPORT": "stdout",
                }
            )
            for message in messages
        )
        monkeypatch.setattr(
            operations, "_run", lambda argv, journal=journal: journal if "_SYSTEMD_USER_UNIT" in argv[2] else ""
        )
        root = tmp_path / priority
        root.mkdir()
        results.append(operations.check(root, [], 100000)[1]["candidates"])
    assert results[0] == results[1]
    assert [row["count"] for row in results[0]] == [1]


@pytest.mark.parametrize(
    ("priority", "message", "times", "expected"),
    [
        (4, "WARNING 週次の作業の判定を起動できない", [0], []),
        (4, "WARNING 週次の作業の判定を起動できない", [0, 900], []),
        (4, "WARNING 週次の作業の判定を起動できない", [0, 900, 1800], [("warning", 3)]),
        (6, "INFO app-server daemonは自動再起動しない", [0, 900, 1800], []),
    ],
    ids=["single", "twice", "every-15-minutes", "routine-information"],
)
def test_warning_repeated_at_long_intervals_is_a_candidate(priority, message, times, expected):
    events = [(float(stamp), priority, message) for stamp in times]
    assert [(row["kind"], row["count"]) for row in operations._candidates(events)] == expected


def test_update_failure_recorded_in_the_same_second_as_the_check_is_found_by_the_next_check(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "_journal_available", lambda _: False)
    report = tmp_path / "sync-report.json"
    report.write_text('{"exit_code":0}', encoding="utf-8")
    os.utime(report, (900, 900))
    assert not operations.check(tmp_path, [], 1000.3)[4]["candidates"]
    report.write_text('{"exit_code":1}', encoding="utf-8")
    os.utime(report, (1000, 1000))
    assert [item["kind"] for item in operations.check(tmp_path, [], 11800.3)[4]["candidates"]] == ["error"]
    assert not operations.check(tmp_path, [], 22600.3)[4]["candidates"]
