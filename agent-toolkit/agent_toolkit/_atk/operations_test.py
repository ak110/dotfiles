from __future__ import annotations

import json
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
        return "\n".join(
            json.dumps({"__REALTIME_TIMESTAMP": str(stamp * 1000000), "PRIORITY": "3", "MESSAGE": "read error"})
            for stamp in [13000, 99000, 99001]
        )

    monkeypatch.setattr(operations, "_run", read)
    assert _main(tmp_path, "ops", "check") == 0
    results = json.loads(capsys.readouterr().out)
    assert len(results) == 6
    assert results[0]["candidates"] == [
        {"kind": "error", "cause": "read error", "count": 2, "first": operations._iso(99000), "last": operations._iso(99001)}
    ]
    assert all("--since" in args and "@13600.000000" in args for args in commands)
    assert _main(tmp_path, "ops", "check") == 0
    assert not any(row["candidates"] for row in json.loads(capsys.readouterr().out))


def test_registered_source_retry_and_repeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sources = [{"name": "app", "repo": "example.org/team/app", "argv": ["reader", "{since}"]}]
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
def test_only_running_journals(name, monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda _: True)
    monkeypatch.setattr(operations.shutil, "which", lambda _: "journalctl")
    for state in ["inactive", "active"]:
        monkeypatch.setattr(operations, "_run", lambda argv, state=state: f"ActiveState={state}\n")
        assert operations._journal_available(name) == (state == "active")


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
