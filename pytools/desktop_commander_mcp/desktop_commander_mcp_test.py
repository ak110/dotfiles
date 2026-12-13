import json
import pathlib
import sys

import pytest

from pytools.desktop_commander_mcp import _launch

_MB = 1024 * 1024


@pytest.fixture(name="conf")
def _conf(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    conf = tmp_path / "conf"
    monkeypatch.setenv(_launch.CONF_ENV, str(conf))
    monkeypatch.delenv("MCP_PUBLIC_HOST", raising=False)
    return conf


def _write_size(path: pathlib.Path, size: int, marker: bytes) -> None:
    with path.open("wb") as stream:
        stream.write(marker)
        stream.truncate(size)


@pytest.mark.parametrize(("size", "rotated"), [(10 * _MB + 1, True), (10 * _MB, False), (1, False)])
def test_log_over_10mb_moves_to_single_backup(tmp_path: pathlib.Path, size: int, rotated: bool) -> None:
    log = tmp_path / "bridge.log"
    backup = tmp_path / "bridge.log.1"
    _write_size(log, size, b"current")
    _write_size(backup, 5, b"older")
    assert _launch.rotate_log(log) is rotated
    assert backup.read_bytes().startswith(b"current" if rotated else b"older")
    assert log.exists() is not rotated
    assert sorted(path.name for path in tmp_path.iterdir()) == (["bridge.log.1"] if rotated else ["bridge.log", "bridge.log.1"])


def test_missing_log_is_not_rotated(tmp_path: pathlib.Path) -> None:
    assert _launch.rotate_log(tmp_path / "proxy.log") is False


def test_bridge_keeps_stdin_open_and_passes_fixed_entries(conf: pathlib.Path, tmp_path: pathlib.Path) -> None:
    record = tmp_path / "record.json"
    supergateway = tmp_path / "supergateway.py"
    supergateway.write_text(
        "import json, sys, threading\n"
        "reader = threading.Thread(target=sys.stdin.read, daemon=True)\n"
        "reader.start()\n"
        "reader.join(0.5)\n"
        f"json.dump({{'argv': sys.argv[1:], 'stdin_open': reader.is_alive()}}, open({str(record)!r}, 'w'))\n"
        "print('supergateway started')\n",
        encoding="utf-8",
    )
    conf.mkdir()
    _write_size(conf / "bridge.log", 10 * _MB + 1, b"old log")
    code = _launch.main(
        [
            "bridge",
            "--node",
            sys.executable,
            "--supergateway",
            str(supergateway),
            "--desktop-commander",
            str(tmp_path / "desktop commander.js"),
        ]
    )
    assert code == 0
    result = json.loads(record.read_text(encoding="utf-8"))
    assert result["stdin_open"] is True
    # supergatewayは`--stdio`をシェルで起動するため、空白を含むパスも1つの引数として引用する。  pyfltr: allow-comment
    assert result["argv"][:2] == ["--stdio", _launch._shell_join([sys.executable, str(tmp_path / "desktop commander.js")])]
    assert "'" in result["argv"][1] or '"' in result["argv"][1]
    assert result["argv"][2:] == [
        "--outputTransport",
        "streamableHttp",
        "--stateful",
        "--host",
        "127.0.0.1",
        "--port",
        "8010",
        "--streamableHttpPath",
        "/mcp",
    ]
    log = (conf / "bridge.log").read_text(encoding="utf-8")
    assert "supergateway started" in log
    assert "終了: exit=0" in log
    assert (conf / "bridge.log.1").read_bytes().startswith(b"old log")


def test_proxy_without_public_host_fails_with_guidance(conf: pathlib.Path) -> None:
    assert _launch.main(["proxy"]) == 1
    assert "public_host" in (conf / "proxy.log").read_text(encoding="utf-8")


def test_proxy_reads_public_host_and_runs_vendored_server(conf: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conf.mkdir()
    (conf / "public_host").write_text("pc.example.ts.net\n", encoding="utf-8")
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run_child(log: pathlib.Path, command: list[str], environment: dict[str, str], *, stdin: int) -> int:
        del log, stdin
        calls.append((command, environment))
        return 0

    monkeypatch.setattr(_launch, "_run_child", run_child)
    assert _launch.main(["proxy"]) == 0
    [(command, environment)] = calls
    assert command == [sys.executable, "-m", "pytools.desktop_commander_mcp.server"]
    assert environment["MCP_PUBLIC_HOST"] == "pc.example.ts.net"
    assert environment["MCP_PROXY_CONF"] == str(conf)
    assert (environment["MCP_PROXY_PORT"], environment["MCP_UPSTREAM_PORT"]) == ("8020", "8010")


def test_launch_error_is_written_to_log(conf: pathlib.Path, tmp_path: pathlib.Path) -> None:
    code = _launch.main(
        [
            "bridge",
            "--node",
            str(tmp_path / "missing-node"),
            "--supergateway",
            "sg.js",
            "--desktop-commander",
            "dc.js",
        ]
    )
    assert code == 1
    assert "FileNotFoundError" in (conf / "bridge.log").read_text(encoding="utf-8")
