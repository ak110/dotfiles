import base64
import dataclasses
import importlib.util
import io
import json
import os
import pathlib
import shlex
import subprocess
import sys
import threading
import types
import typing

import pytest
import quart

from agent_toolkit._atk import place, public_model_prices
from agent_toolkit._atk.serve import remote as _atk_serve_remote
from agent_toolkit._atk.serve import sessions, sessions_local, sessions_models, shell_routes
from agent_toolkit._common import model_pricing, session_record_paths
from agent_toolkit._testing import session_tree
from agent_toolkit._testing.serve_sessions_support import (
    _age,
    _context,
    _count_record_opens,
    _helper_list,
    _helper_runner,
    _load_remote_helper,
    _no_user_corpus,
    _runner_returning,
    _write,
)

_RESTRICTED_RUNNER = """
# 接続元が uv run の --with で用意する依存だけを、ヘルパーから import できるようにする。
import importlib.abc
import sys

allowed = set(sys.stdlib_module_names) | {
    "agent_toolkit",
    "platformdirs",
    "psutil",
    "watchdog",
    "filelock",
    "markdown_it",
    "mdurl",
    "linkify_it",
    "uc_micro",
    "pydantic",
    "pydantic_core",
    "annotated_types",
    "typing_extensions",
    "typing_inspection",
    "yaml",
    "_yaml",
}


class _RemoteRuntimeOnly(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        top = name.partition(".")[0]
        # 拡張モジュールの実行時情報とプラットフォーム別の構成情報は、配布物の一部として読み込まれる。
        if top not in allowed and not top.startswith(("_sysconfigdata_", "_cython_", "cython_runtime")):
            raise ImportError(f"リモートの実行環境に無いモジュール: {name}")
        return None


sys.meta_path.insert(0, _RemoteRuntimeOnly())
helper_path, *operation = sys.argv[1:]
sys.argv = [helper_path, *operation]
namespace = {"__name__": "__main__", "__file__": helper_path}
with open(helper_path, encoding="utf-8") as file:
    exec(compile(file.read(), helper_path, "exec"), namespace)
"""


@pytest.mark.parametrize(
    "operation",
    [
        ["list"],
        ["serve"],
        ["agents-list"],
        ["agents-list-all"],
        ["process-loop-running"],
        ["process-loop-reports"],
        ["process-loop-directives"],
        ["process-loop-transcript", "-", "5"],
    ],
)
def test_helper_imports_only_remote_runtime_dependencies(operation: list[str]) -> None:
    helper_path = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "atk_serve_sessions_remote_helper.py"
    completed = subprocess.run(
        [sys.executable, "-c", _RESTRICTED_RUNNER, str(helper_path), *operation],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    payload = json.loads(completed.stdout)
    assert "read_failure" not in payload, payload
    if operation == ["list"]:
        assert payload["entries"] == []
    elif operation[0].startswith("agents-list"):
        assert payload["roots"] == []
    elif operation[0] == "process-loop-running":
        assert payload == {"running": False, "place": str(here := place.current()), "system": here.system}
    elif operation[0] == "process-loop-reports":
        assert payload == {"reports": []}
    elif operation[0] == "process-loop-directives":
        assert payload == {"kept": [], "lane_reason_state": "none"}
    elif operation[0] == "process-loop-transcript":
        assert payload == {"events": [], "before": None, "running": False}
    else:
        assert payload["type"] == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("compress", [True, False], ids=["helper-zlib", "old-helper-data"])
@pytest.mark.parametrize("engine", ["claude", "codex"])
async def test_remote_large_record_matches_local_tail(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str, compress: bool
) -> None:
    """圧縮した本文と古いヘルパーの非圧縮の本文のどちらからも、ローカルと同じ詳細を返す。 pyfltr: allow-comment"""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    helper = _load_remote_helper()
    path = tmp_path / (".claude/projects/repo/large.jsonl" if engine == "claude" else "codex/sessions/rollout-large.jsonl")
    path.parent.mkdir(parents=True)
    latest = (
        {"type": "user", "message": {"content": "最新の発話"}}
        if engine == "claude"
        else {"type": "response_item", "payload": {"role": "user", "content": [{"text": "最新の発話"}]}}
    )
    filler = (
        {"type": "user", "message": {"content": "繰り返し" * 20}}
        if engine == "claude"
        else {"type": "response_item", "payload": {"role": "user", "content": [{"text": "繰り返し" * 20}]}}
    )
    with path.open("wb") as stream:
        stream.seek(128 * 1024 * 1024)
        stream.write(b"\n" + json.dumps(filler, ensure_ascii=False).encode())
        stream.write(b"\n" + json.dumps(latest, ensure_ascii=False).encode() + b"\n")
    monkeypatch.setattr(sessions_models, "DETAIL_RECORD_BYTES", 512)

    async def runner(_host: str, op: str, args: list[str]) -> str:
        assert op == "read"
        assert args[1:] == ["zlib"]
        payload = helper._read_payload(args[0], compress=args[1] if compress else None)
        assert ("data_zlib" in payload, "data" in payload) == (compress, not compress)
        return json.dumps(payload)

    context = sessions.create_context(
        hostname="local",
        claude_home=tmp_path / ".claude",
        codex_home=tmp_path / "codex",
        remote_hosts=["remote"],
        ssh_runner=runner,
    )
    local = sessions.read_local_detail(context, engine, str(path))
    remote = await sessions.session_detail(context, engine, "remote", str(path))
    # 遠隔のsession_idはCodexでもファイル名の語幹とする既存の挙動であり、本試験の対象外とする。 pyfltr: allow-comment
    assert {key: value for key, value in remote.items() if key not in {"host", "cost", "session_id"}} == {
        key: value for key, value in local.items() if key not in {"host", "cost", "cost_pending", "session_id"}
    }
    assert remote["events"] == local["events"]
    assert remote["events"][-1]["text"] == "最新の発話"
    assert remote["omitted_bytes"] == local["omitted_bytes"] > 128 * 1024 * 1024
    assert remote["broken_lines"] == 0
    assert remote["cost"] == sessions.read_local_cost(context, engine, str(path))


@pytest.mark.parametrize("codex_root", ["sessions/2026/09/05", "archived_sessions"])
def test_remote_helper_listing_returns_cwd_and_first_user_message(tmp_path: pathlib.Path, codex_root: str) -> None:
    claude = _write(
        tmp_path / ".claude" / "projects" / "encoded-path" / "remote-claude.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-09-05T00:00:00Z",
                "cwd": "/remote/claude",
                "message": {"content": "Claude先頭\n続き"},
            }
        ],
    )
    codex_home = tmp_path / "codex-home"
    codex = _write(
        codex_home / codex_root / "rollout-remote-codex.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {"cwd": "/remote/codex", "timestamp": "2026-09-06T00:00:00Z"},
            },
            {"type": "response_item", "payload": {"role": "user", "content": [{"text": "Codex先頭\n続き"}]}},
        ],
    )
    os.utime(claude, (1_900_000_000, 1_900_000_000))
    os.utime(codex, (1_700_000_000, 1_700_000_000))
    environment = os.environ.copy()
    environment.update({"HOME": str(tmp_path), "CODEX_HOME": str(codex_home)})

    result = subprocess.run(
        [
            sys.executable,
            str(pathlib.Path(__file__).resolve().parents[3] / "scripts" / "atk_serve_sessions_remote_helper.py"),
            "list",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )
    entries = {entry["path"]: entry for entry in json.loads(result.stdout)["entries"]}

    assert entries[str(claude)]["cwd"] == "/remote/claude"
    assert entries[str(claude)]["first_user_message"] == "Claude先頭"
    assert entries[str(claude)]["started_at"] == "2026-09-05T00:00:00Z"
    assert entries[str(codex)]["cwd"] == "/remote/codex"
    assert entries[str(codex)]["first_user_message"] == "Codex先頭"
    assert entries[str(codex)]["started_at"] == "2026-09-06T00:00:00Z"
    assert [entry["path"] for entry in json.loads(result.stdout)["entries"]] == [str(codex), str(claude)]
    assert all("project" not in entry for entry in entries.values())


def test_remote_helper_listing_links_recorded_delegation(tmp_path: pathlib.Path) -> None:
    project = tmp_path / ".claude" / "projects" / "repo"
    parent = _write(
        project / "parent.jsonl",
        [
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "mcp__agents_server__start", "id": "call"}]},
            },
            {
                "type": "user",
                "toolUseResult": {"session_id": "child", "label": "exec-lane-search"},
                "message": {"content": [{"type": "tool_result", "tool_use_id": "call", "content": "起動"}]},
            },
        ],
    )
    child = _write(project / "child.jsonl", [{"type": "user", "message": {"content": "子"}}])
    environment = os.environ.copy()
    environment.update({"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "codex")})

    result = subprocess.run(
        [
            sys.executable,
            str(pathlib.Path(__file__).resolve().parents[3] / "scripts" / "atk_serve_sessions_remote_helper.py"),
            "list",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )
    entries = {entry["path"]: entry for entry in json.loads(result.stdout)["entries"]}

    assert entries[str(child)]["parent_path"] == str(parent)
    assert entries[str(child)]["label"] == "exec-lane-search"

    search = subprocess.run(
        [
            sys.executable,
            str(pathlib.Path(__file__).resolve().parents[3] / "scripts" / "atk_serve_sessions_remote_helper.py"),
            "search",
            base64.b64encode("子".encode()).decode(),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )
    assert json.loads(search.stdout) == {
        "paths": [str(child)],
        "incomplete": False,
        "unavailable": False,
        "retry_paths": [],
    }
    selected = base64.b64encode(json.dumps([str(parent)]).encode()).decode()
    targeted = subprocess.run([*search.args, selected], check=True, capture_output=True, text=True, env=environment)
    assert json.loads(targeted.stdout)["paths"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("future", "priced"), [(False, False), (True, False), (True, True)])
async def test_local_and_remote_detail_use_same_family_cost(tmp_path: pathlib.Path, future: bool, priced: bool) -> None:
    """表にないモデルの単価を画面のホストだけが持つ時も、別のホストの記録の推定費用は同じ額になる。  pyfltr: allow-comment"""
    unknown = future and not priced
    if priced:
        saved = tmp_path / "state/agent-toolkit/serve" / public_model_prices.FILENAME
        saved.parent.mkdir(parents=True)
        price = model_pricing.ModelPrice((100_000, 0, 0, 200_000), "試験")
        saved.write_text(public_model_prices.dumps(public_model_prices.Prices({"future-model": price})), encoding="utf-8")
    parent = tmp_path / ".claude/projects/proj/parent.jsonl"
    identity = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    records = [
        {"type": "user", "timestamp": "2026-10-20T12:00:00Z", "cwd": "/work", "message": {"role": "user", "content": "依頼"}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "launch", "name": "mcp__agents_server__start", "input": {}}],
            },
        },
        {
            "type": "user",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "launch", "content": "完了"}]},
            "toolUseResult": {"session_id": identity},
        },
        {"type": "cost-state", "timestamp": "2026-10-20T12:01:00Z", "totalCostUSD": 5},
    ]
    records.extend(
        [
            {
                "type": "api-request-blob",
                "timestamp": "2026-10-20T12:01:01Z",
                "message": {
                    "id": "request-copy",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1000, "output_tokens": 100},
                },
            },
            {
                "type": "api-request-blob",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "launch", "content": "コピー"}]},
                "toolUseResult": {"session_id": "not-a-launched-session"},
            },
        ]
    )
    if future:
        records.append(
            {
                "type": "assistant",
                "timestamp": "2026-10-20T12:02:00Z",
                "message": {"id": "future", "model": "future-model", "usage": {"input_tokens": 10, "output_tokens": 20}},
            }
        )
    _write(parent, records)
    _write(
        parent.with_suffix("") / "subagents/agent-sub.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-20T12:00:01Z",
                "message": {"id": "sub", "model": "claude-opus-5-5", "usage": {"input_tokens": 1000, "output_tokens": 100}},
            },
        ],
    )
    _write(
        tmp_path / f"codex/sessions/2026/10/20/rollout-child-{identity}.jsonl",
        [
            {"type": "session_meta", "payload": {"id": identity}},
            {"type": "turn_context", "payload": {"model": "gpt-6-sol"}},
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 100, "output_tokens": 50},
                        "total_token_usage": {"total_tokens": 150},
                    },
                },
            },
        ],
    )
    environment = dict(os.environ)
    environment.update(
        {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "CODEX_HOME": str(tmp_path / "codex"),
            "XDG_STATE_HOME": str(tmp_path / "remote-state"),
            "LOCALAPPDATA": str(tmp_path / "remote-state"),
        }
    )
    runner = _helper_runner(environment, only_op="read")

    context = sessions.create_context(
        hostname="local",
        claude_home=tmp_path / ".claude",
        codex_home=tmp_path / "codex",
        state_dir=tmp_path / "state/agent-toolkit",
        remote_hosts=["remote"],
        ssh_runner=runner,
    )
    local_detail = sessions.read_local_detail(context, "claude", str(parent))
    assert local_detail["cost"] is None
    assert local_detail["cost_pending"] is True
    local = await sessions.session_cost(context, "claude", "local", str(parent))
    remote = await sessions.session_detail(context, "claude", "remote", str(parent))
    assert remote["cost"] == local
    known = 5.0007 + (5 if priced else 0)
    assert local["known_usd"] == pytest.approx(known)
    assert not local["incomplete"]
    assert local["estimated_usd"] == (None if unknown else pytest.approx(known))
    assert local["unknown_responses"] == int(unknown)
    assert local["breakdown"]["claude_subagents"]["known_usd"] == 0
    with pytest.raises(sessions.SessionNotFoundError):
        await sessions.session_cost(context, "claude", "remote", str(parent))


def test_local_and_remote_listing_link_children_from_every_launch_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """ローカルの一覧とリモート補助が、親子の全情報源と件数上限で外れた親について同じ親子を返す。

    実行系の異なる親子、Codexの親thread、登録簿の委譲元だけで親が決まる委譲先が親を持たないと、
    画面の第1階層へ並ぶ。親の記録に起動結果がある委譲先では、登録簿の委譲元より起動結果を優先する。
    件数上限で外れた親を戻さないと、その子が親を持たない項目として並ぶ。
    """
    state_dir = tmp_path / "state" / "agent-toolkit"
    tree = session_tree.write_session_tree(tmp_path / ".claude", tmp_path / "codex", state_dir)
    monkeypatch.setattr(sessions_local, "MAX_LIST_ENTRIES", session_tree.TOTAL_ENTRIES - 1)
    context = sessions.create_context(
        hostname="local-host", claude_home=tmp_path / ".claude", codex_home=tmp_path / "codex", state_dir=state_dir
    )

    local = sessions.list_local_sessions(context)

    local_parents = {entry.path: entry.parent_path for entry in local if entry.parent_path is not None}
    assert local_parents == tree.expected_parents
    assert len(local) == session_tree.TOTAL_ENTRIES
    assert str(tree.paths[session_tree.OLD_PARENT_ID]) in {entry.path for entry in local}

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir.parent))
    helper = _load_remote_helper()
    monkeypatch.setattr(helper, "MAX_LIST_ENTRIES", session_tree.TOTAL_ENTRIES - 1)
    remote = helper._list_payload()["entries"]
    remote_parents = {entry["path"]: entry["parent_path"] for entry in remote if entry.get("parent_path")}
    assert remote_parents == tree.expected_parents
    assert len(remote) == session_tree.TOTAL_ENTRIES
    assert all("codex_parent_thread_id" not in entry for entry in remote)


def test_remote_helper_applies_the_same_exclusion_as_the_local_listing(tmp_path: pathlib.Path) -> None:
    corpus = _no_user_corpus(tmp_path)
    context = sessions.create_context(
        hostname="local-host", claude_home=tmp_path / ".claude", codex_home=tmp_path / "codex-home"
    )

    remote = {entry["path"] for entry in _helper_list(tmp_path)}
    local = {entry.path for entry in sessions.list_local_sessions(context)}

    assert remote == local == {str(corpus["spoken"]), str(corpus["codex_spoken"])}
    assert all("has_user_message" not in entry for entry in _helper_list(tmp_path))


@pytest.mark.asyncio
async def test_half_of_a_cut_emoji_on_a_remote_host_keeps_its_list_readable(tmp_path: pathlib.Path) -> None:
    remote = tmp_path / "remote"
    project = remote / ".claude" / "projects" / "proj"
    for name, message in (("whole", "無事な発話"), ("cut", "切れた\ud83d")):
        record = _write(project / f"{name}.jsonl", [])
        entry = {"type": "user", "timestamp": "2026-09-01T00:00:00Z", "message": {"content": message}}
        record.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    environment = {**os.environ, "HOME": str(remote), "CODEX_HOME": str(remote / "codex")}
    helper = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "atk_serve_sessions_remote_helper.py"
    resident = subprocess.run(
        [sys.executable, str(helper), "serve"],
        input='{"id": 1, "op": "list"}\n',
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env=environment,
    )
    (listed,) = [row for line in resident.stdout.splitlines() if (row := json.loads(line))["type"] == "response"]
    context = dataclasses.replace(
        _context(tmp_path / "local", remote_hosts=["remote-host"]), runner=_helper_runner(environment, only_op="list")
    )

    entries, warnings = await sessions.list_sessions(context)

    assert listed["ok"] and {entry["first_user_message"] for entry in listed["entries"]} == {"無事な発話", "切れた?"}
    assert {entry.first_user_message for entry in entries} == {"無事な発話", "切れた?"}
    assert not warnings


@pytest.mark.asyncio
async def test_entries_from_an_old_remote_helper_are_not_excluded(tmp_path: pathlib.Path) -> None:
    runner, _ = _runner_returning(
        {"ok": True, "entries": [{"engine": "codex", "path": "/r/rollout-x.jsonl", "first_user_message": None}]}
    )
    context = _context(tmp_path, remote_hosts=["remote-host"], ssh_runner=runner)

    entries, _warnings = await sessions.list_sessions(context)

    assert [(entry.host, entry.path) for entry in entries] == [("remote-host", "/r/rollout-x.jsonl")]


def test_remote_helper_is_started_with_observation_dependencies() -> None:
    (command_line,) = _atk_serve_remote.remote_command_argv(
        sessions.REMOTE_BOOTSTRAP, "serve", [], python="3.15.2", offline=True
    )
    argv = shlex.split(command_line, posix=False)

    with_values = [argv[index + 1] for index, value in enumerate(argv) if value == "--with"]
    assert with_values == [
        '"watchdog>=6.0.0,!=7.0.0"',
        '"platformdirs>=4.0"',
        '"psutil>=7.2"',
        '"filelock>=3.30"',
        '"markdown-it-py[linkify]>=4.0.0"',
        '"pydantic>=2"',
        '"pyyaml"',
    ]


def test_remote_helper_serve_mode_reuses_unchanged_records(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    record = _write(
        home / ".claude" / "projects" / "proj" / "session.jsonl",
        [{"type": "user", "timestamp": "2026-09-01T00:00:00Z", "message": {"content": "やあ"}}],
    )
    _age(record)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    helper_path = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "atk_serve_sessions_remote_helper.py"
    spec = importlib.util.spec_from_file_location("_atk_serve_sessions_remote_helper_under_test", helper_path)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    def no_watch() -> tuple[None, typing.Any]:
        return None, None

    monkeypatch.setattr(helper, "_start_watch", no_watch)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"id": 1, "op": "list"}\n{"id": 2, "op": "list"}\n'))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    opened = _count_record_opens(monkeypatch)

    assert helper._serve() == 0

    responses = [json.loads(line) for line in output.getvalue().splitlines() if '"response"' in line]
    assert [response["id"] for response in responses] == [1, 2]
    assert responses[0]["entries"] == responses[1]["entries"]
    assert [entry["path"] for entry in responses[1]["entries"]] == [str(record)]

    assert opened == [record, record]


def test_remote_helper_gives_root_rows_the_first_message_as_title(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """他のホストの根の行にも、serveのホストの根と同じく会話の最初の発話を題名として付ける。  pyfltr: allow-comment"""
    home = tmp_path / "home"
    _write(
        home / ".claude" / "projects" / "proj" / "root-session.jsonl",
        [{"type": "user", "timestamp": "2026-09-01T00:00:00Z", "message": {"content": "リモートの依頼"}}],
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    helper_path = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "atk_serve_sessions_remote_helper.py"
    spec = importlib.util.spec_from_file_location("_atk_serve_sessions_remote_helper_under_test", helper_path)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    monkeypatch.setattr(helper, "_agent_listing", lambda _all: [{"id": "root-session", "engine": "claude", "children": []}])

    payload = helper._agents_payload("agents-list")

    assert payload["roots"][0]["title"] == "リモートの依頼"
    assert [item["engine"] for item in payload["records"]["root-session"]] == ["claude"]


def test_remote_helper_serve_mode_answers_agents_list_during_a_long_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    helper_path = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "atk_serve_sessions_remote_helper.py"
    spec = importlib.util.spec_from_file_location("_atk_serve_sessions_remote_helper_under_test", helper_path)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    answered = threading.Event()

    class Output(io.StringIO):
        def write(self, text: str) -> int:
            if '"id": 2' in text:
                answered.set()
            return super().write(text)

    def slow_scan(*_args: object) -> dict[str, object]:
        return {"entries": [], "agents_list_answered_during_scan": answered.wait()}

    monkeypatch.setattr(helper, "_start_watch", lambda: (None, None))
    monkeypatch.setattr(helper, "_list_payload", slow_scan)
    monkeypatch.setattr(helper, "_agents_payload", lambda *_args: {"roots": [], "records": {}})
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"id": 1, "op": "list"}\n{"id": 2, "op": "agents-list"}\n'))
    output = Output()
    monkeypatch.setattr(sys, "stdout", output)

    assert helper._serve() == 0

    responses = [json.loads(line) for line in output.getvalue().splitlines() if '"response"' in line]
    assert [response["id"] for response in responses] == [2, 1]
    assert responses[1]["agents_list_answered_during_scan"] is True


def test_remote_helper_serve_mode_answers_reads_while_process_loop_status_is_collected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """process-loopの集計中も、稼働の照会・発話・記録の読み取りが集計の終わりを待たずに応答する。  pyfltr: allow-comment"""
    helper = _load_remote_helper()
    answered = {2: threading.Event(), 3: threading.Event(), 4: threading.Event()}

    class Output(io.StringIO):
        def write(self, text: str) -> int:
            for key, event in answered.items():
                if f'"id": {key},' in text:
                    event.set()
            return super().write(text)

    def payload(op: str, _args: object) -> dict[str, object]:
        if op == helper.process_loop_remote.STATUS:
            during = all(event.wait() for event in answered.values())
            return {"status": {"reads_answered_during_collect": during}}
        if op == helper.process_loop_remote.RUNNING:
            return {"running": True}
        return {"events": [], "before": None, "running": True}

    monkeypatch.setattr(helper, "_start_watch", lambda: (None, None))
    monkeypatch.setattr(helper.process_loop_remote, "payload", payload)
    monkeypatch.setattr(helper, "_read_payload", lambda _path, **_kwargs: {"events": []})
    requests = [
        {"id": 1, "op": "process-loop-status", "at": 0, "previous": None},
        {"id": 2, "op": "process-loop-running"},
        {"id": 3, "op": "process-loop-transcript", "before": None, "limit": 5},
        {"id": 4, "op": "read", "path": "x"},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("".join(json.dumps(request) + "\n" for request in requests)))
    output = Output()
    monkeypatch.setattr(sys, "stdout", output)

    assert helper._serve() == 0

    responses = [json.loads(line) for line in output.getvalue().splitlines() if '"response"' in line]
    assert [response["id"] for response in responses][-1] == 1
    assert responses[-1]["status"] == {"reads_answered_during_collect": True}


@pytest.mark.asyncio
async def test_remote_detail_session_name_follows_local_rules(tmp_path: pathlib.Path) -> None:
    """実際のremote helperのreadを経由し、リモートの記録にもローカルと同じ規則でセッション名を付ける。

    Claude Codeは記録本文の`custom-title`から、Codexはリモートホストの`session_index.jsonl`からヘルパーが返す
    `thread_name`から得る。
    """
    remote_home = tmp_path / "remote-home"
    codex_home = remote_home / "codex"
    claude = _write(
        remote_home / ".claude" / "projects" / "proj" / "remote-claude.jsonl",
        [
            {"type": "user", "timestamp": "2026-09-05T00:00:00Z", "cwd": "/remote", "message": {"content": "やあ"}},
            {"type": "ai-title", "aiTitle": "生成題名"},
            {"type": "custom-title", "customTitle": "リモートの名前"},
        ],
    )
    codex = _write(
        codex_home
        / "sessions"
        / "2026"
        / "09"
        / "05"
        / "rollout-2026-09-05T00-00-00-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl",
        [
            {"type": "session_meta", "payload": {"cwd": "/remote", "timestamp": "2026-09-05T00:00:00Z"}},
            {"type": "response_item", "payload": {"role": "user", "content": [{"text": "やあ"}]}},
        ],
    )
    unnamed = _write(
        codex_home
        / "sessions"
        / "2026"
        / "09"
        / "05"
        / "rollout-2026-09-05T00-00-01-ffffffff-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl",
        [{"type": "response_item", "payload": {"role": "user", "content": [{"text": "名前なし"}]}}],
    )
    _write(
        codex_home / "session_index.jsonl",
        [
            {
                "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                "thread_name": "リモートのthread",
                "updated_at": "2026-09-05T00:00:00Z",
            }
        ],
    )
    environment = dict(os.environ)
    environment.update({"HOME": str(remote_home), "USERPROFILE": str(remote_home), "CODEX_HOME": str(codex_home)})
    environment.pop("CLAUDE_CONFIG_DIR", None)
    context = _context(tmp_path, remote_hosts=["remote"], ssh_runner=_helper_runner(environment))

    claude_detail = await sessions.session_detail(context, "claude", "remote", str(claude))
    codex_detail = await sessions.session_detail(context, "codex", "remote", str(codex))
    unnamed_detail = await sessions.session_detail(context, "codex", "remote", str(unnamed))

    assert claude_detail["session_name"] == "リモートの名前"
    assert codex_detail["session_name"] == "リモートのthread"
    assert unnamed_detail["session_name"] is None
    assert "project" not in codex_detail


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_search_retries_only_timed_out_records_and_keeps_other_matches(tmp_path, monkeypatch, remote):
    helper = _load_remote_helper()
    host = "peer" if remote else "local-host"
    paths = [str(tmp_path / f"{name}.jsonl") for name in ("denied", "good", "slow")]
    entries = [
        helper.sessions_models.SessionSummary("claude", host, None, "message", str(index), path, None, None, None)
        for index, path in enumerate(paths)
    ]
    calls = []
    recovered = False

    def matches(path, *_args, **_kwargs):
        calls.append(path.stem)
        if path.stem == "denied":
            raise PermissionError
        if path.stem == "slow" and not recovered:
            raise TimeoutError
        return True

    async def listing(_context):
        return entries, []

    async def runner(_host, op, args):
        assert op == "search"
        return json.dumps(helper._search_payload(args[0], paths_b64=args[1] if len(args) > 1 else ""))

    monkeypatch.setattr(sessions, "list_sessions", listing)
    monkeypatch.setattr(sessions, "is_local_record_path", lambda *_args: True)
    monkeypatch.setattr(sessions, "record_matches", matches)
    monkeypatch.setattr(helper.sessions_models, "record_matches", matches)
    monkeypatch.setattr(helper, "_is_safe_record_path", lambda _path: True)
    monkeypatch.setattr(helper, "_list_payload", lambda *_args: {"entries": [entry.to_json() for entry in entries]})
    context = _context(tmp_path, remote_hosts=[host] if remote else [], ssh_runner=runner)

    result, unavailable, retry = await sessions.search_sessions(context, "match")
    assert [entry.path for entry in result] == [paths[1]]
    assert unavailable == [host]
    assert retry == {host: [paths[2]]}
    assert calls == ["denied", "good", "slow"]
    calls.clear()
    recovered = True
    result, unavailable, retry = await sessions.search_sessions(context, "match", retry)
    assert [entry.path for entry in result] == [paths[2]]
    assert not unavailable and not retry
    assert calls == ["slow"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rpc", [False, True])
@pytest.mark.parametrize(
    ("failure", "status", "kind"),
    [
        (PermissionError, 403, "permission"),
        (FileNotFoundError, 404, "missing"),
        (TimeoutError, 503, "timeout"),
        (ConnectionError, 503, "transport"),
        (ValueError, 500, "unknown"),
    ],
)
async def test_remote_detail_api_preserves_read_failure(tmp_path, monkeypatch, caplog, rpc, failure, status, kind):
    helper = _load_remote_helper()

    def read(_path, **_options):
        raise failure("診断対照 token=synthetic-test-value")

    monkeypatch.setattr(helper, "_read_payload", read)

    async def request(op, args):
        return helper._handle_request({"id": 1, "op": op, **args}, None, None)

    async def runner(_host, op, args):
        assert not rpc and op == "read"
        stdout = io.StringIO()
        monkeypatch.setattr(sys, "argv", ["helper", op, *args])
        monkeypatch.setattr(sys, "stdout", stdout)
        assert helper.main() == 0
        return stdout.getvalue()

    context = _context(tmp_path, remote_hosts=["peer"], ssh_runner=runner)
    if rpc:
        context.state.clients["peer"] = typing.cast(
            typing.Any, types.SimpleNamespace(is_connected=lambda: True, request=request)
        )
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    shell_routes.register_session_routes(app, context, typing.cast(typing.Any, None))
    client = app.test_client()
    for _ in range(2):
        response = await client.get(
            "/api/sessions/detail", query_string={"host": "peer", "engine": "claude", "path": "/records/run.jsonl"}
        )
        assert response.status_code == status
        assert response.headers["X-Atk-Read-Failure"] == kind
        assert "診断対照" not in await response.get_data(as_text=True)
    if status == 500:
        assert caplog.text.count("ValueError: 診断対照") == 1
        assert "[REDACTED]" in caplog.text
    assert "synthetic-test-value" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("rpc", [False, True])
async def test_legacy_untyped_403_is_not_claimed_to_be_a_permission_failure(tmp_path, rpc):
    async def request(_op, _args):
        return {"read_failure": 403}

    async def runner(_host, _op, _args):
        return json.dumps({"read_failure": 403})

    context = _context(tmp_path, remote_hosts=["peer"], ssh_runner=runner)
    if rpc:
        context.state.clients["peer"] = typing.cast(
            typing.Any, types.SimpleNamespace(is_connected=lambda: True, request=request)
        )
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    shell_routes.register_session_routes(app, context, typing.cast(typing.Any, None))
    response = await app.test_client().get(
        "/api/sessions/detail", query_string={"host": "peer", "engine": "claude", "path": "/records/run.jsonl"}
    )
    assert response.status_code == 500
    assert response.headers["X-Atk-Read-Failure"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["list", "search"])
@pytest.mark.parametrize("temporary", [False, True])
async def test_session_ssh_255_does_not_retry_auth_rejection(tmp_path, monkeypatch, op, temporary):
    helper = _load_remote_helper()
    peer = "peer"
    entries = [
        helper.sessions_models.SessionSummary("claude", host, None, "message", host, f"/{host}/run.jsonl", None, None, None)
        for host in ("local-host", peer)
    ]
    calls = []

    async def runner(_host, operation, _args):
        calls.append(operation)
        diagnostic = b"Connection timed out" if temporary else b"user@peer: Permission denied (publickey)."
        raise _atk_serve_remote.RemoteHelperError(255, diagnostic)

    context = _context(tmp_path, remote_hosts=[peer], ssh_runner=runner)
    if op == "list":
        results, warning = await sessions._remote_sessions(context, peer)
        assert not results
        assert warning is not None and warning["retryable"] == str(temporary).lower()
    else:

        async def listing(_context):
            return entries, []

        monkeypatch.setattr(sessions, "list_sessions", listing)
        monkeypatch.setattr(sessions, "is_local_record_path", lambda *_args: True)
        monkeypatch.setattr(sessions, "record_matches", lambda *_args, **_kwargs: True)
        results, unavailable, retry = await sessions.search_sessions(context, "message")
        assert [entry.host for entry in results] == ["local-host"]
        assert unavailable == ([] if temporary else [peer])
        assert retry == ({peer: None} if temporary else {})
    assert calls == [op]


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["local", "remote"])
@pytest.mark.parametrize("moved_to", ["archived_sessions", "sessions", None])
async def test_codex_detail_follows_a_record_moved_by_archive(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str, moved_to: str | None
) -> None:
    """Codexがthreadのアーカイブと解除で記録を移しても、元のパスの詳細要求は移動先を読んで返す。  pyfltr: allow-comment

    両方の保存先に無い記録だけを見つからない（404）とする。
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    helper = _load_remote_helper()
    name = "rollout-2026-09-05T00-00-00-01a24ad2-42bf-7d90-881b-55c4580673f5.jsonl"
    active = tmp_path / "codex" / "sessions" / "2026" / "09" / "05" / name
    archived = tmp_path / "codex" / "archived_sessions" / name
    requested, current = (archived, active) if moved_to == "sessions" else (active, archived)
    if moved_to is not None:
        _write(current, [{"type": "response_item", "payload": {"role": "user", "content": [{"text": "移動後も読める"}]}}])

    async def runner(_host: str, op: str, args: list[str]) -> str:
        assert op == "read"
        return json.dumps(helper._read_payload(args[0]))

    context = sessions.create_context(
        hostname="local",
        claude_home=tmp_path / ".claude",
        codex_home=tmp_path / "codex",
        remote_hosts=["remote"],
        ssh_runner=runner,
    )
    if moved_to is None:
        with pytest.raises((sessions.SessionNotFoundError, FileNotFoundError)):
            await sessions.session_detail(context, "codex", host, str(requested))
        return
    detail = await sessions.session_detail(context, "codex", host, str(requested))
    assert detail["path"] == str(current)
    assert [event["text"] for event in detail["events"]] == ["移動後も読める"]


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["local", "remote"])
@pytest.mark.parametrize("archive", [True, False])
async def test_codex_detail_succeeds_when_the_record_moves_right_after_reading(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str, archive: bool
) -> None:
    """本文を読んだ直後に記録がアーカイブ・解除で移っても、詳細は読んだ本文で成功する。  pyfltr: allow-comment"""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    helper = _load_remote_helper()
    name = "rollout-2026-09-05T00-00-00-01a24ad2-42bf-7d90-881b-55c4580673f5.jsonl"
    active = tmp_path / "codex" / "sessions" / "2026" / "09" / "05" / name
    archived = tmp_path / "codex" / "archived_sessions" / name
    source, target = (active, archived) if archive else (archived, active)
    _write(source, [{"type": "response_item", "payload": {"role": "user", "content": [{"text": "読んだ本文"}]}}])
    target.parent.mkdir(parents=True, exist_ok=True)
    original = sessions_models.read_record_tail

    def read_then_move(path: pathlib.Path) -> tuple[bytes, int]:
        result = original(path)
        if path == source:
            source.replace(target)
        return result

    monkeypatch.setattr(helper.sessions_models, "read_record_tail", read_then_move)
    monkeypatch.setattr(sessions_local, "read_record_tail", read_then_move)

    async def runner(_host: str, op: str, args: list[str]) -> str:
        assert op == "read"
        return json.dumps(helper._handle_request({"id": 1, "op": "read", "path": args[0]}))

    context = sessions.create_context(
        hostname="local",
        claude_home=tmp_path / ".claude",
        codex_home=tmp_path / "codex",
        remote_hosts=["remote"],
        ssh_runner=runner,
    )
    detail = await sessions.session_detail(context, "codex", host, str(source))
    assert [event["text"] for event in detail["events"]] == ["読んだ本文"]
    assert target.is_file() and not source.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["local", "remote"])
async def test_codex_detail_succeeds_when_the_record_returns_while_searching(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    """移動先を探す間に記録が元の保存先へ戻っても、記録が在る限り詳細は成功する。  pyfltr: allow-comment"""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    helper = _load_remote_helper()
    sessions_root, archive_root = session_record_paths.codex_record_roots(tmp_path / "codex")
    name = "rollout-2026-09-05T00-00-00-01a24ad2-42bf-7d90-881b-55c4580673f5.jsonl"
    active = sessions_root / "2026" / "09" / "05" / name
    archived = archive_root / name
    active.parent.mkdir(parents=True)
    _write(archived, [{"type": "response_item", "payload": {"role": "user", "content": [{"text": "戻った記録"}]}}])
    original = session_record_paths._codex_matches

    def unarchive_between_scans(
        session_id: str, directories: typing.Iterable[pathlib.Path], pattern: str
    ) -> tuple[pathlib.Path, ...]:
        directories = tuple(directories)
        found = original(session_id, directories, pattern)
        if directories == (sessions_root,) and archived.exists():
            archived.replace(active)
        return found

    monkeypatch.setattr(session_record_paths, "_codex_matches", unarchive_between_scans)

    async def runner(_host: str, op: str, args: list[str]) -> str:
        assert op == "read"
        return json.dumps(helper._handle_request({"id": 1, "op": "read", "path": args[0]}))

    context = sessions.create_context(
        hostname="local",
        claude_home=tmp_path / ".claude",
        codex_home=tmp_path / "codex",
        remote_hosts=["remote"],
        ssh_runner=runner,
    )
    detail = await sessions.session_detail(context, "codex", host, str(active))
    assert detail["path"] == str(active)
    assert [event["text"] for event in detail["events"]] == ["戻った記録"]
