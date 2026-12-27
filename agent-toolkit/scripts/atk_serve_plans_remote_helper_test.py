import base64
import importlib.util
import io
import json
import os
import pathlib
import queue
import subprocess
import sys
import threading
import typing

import pytest
import watchdog.events
from agent_toolkit._atk.serve import plans
from agent_toolkit._atk.serve.plans import remote as plans_remote
from agent_toolkit._common import watch_observer
from agent_toolkit._plan import viewer_files

_HELPER_PATH = pathlib.Path(__file__).resolve().with_name("atk_serve_plans_remote_helper.py")
_SPEC = importlib.util.spec_from_file_location("atk_serve_plans_remote_helper", _HELPER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
helper = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(helper)

_RESTRICTED_RUNNER = """
import importlib.abc
import sys

allowed = set(sys.stdlib_module_names) | {"agent_toolkit", "platformdirs", "watchdog"}


class _RemoteRuntimeOnly(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name.partition(".")[0] not in allowed:
            raise ImportError(f"リモートの実行環境に無いモジュール: {name}")
        return None


sys.meta_path.insert(0, _RemoteRuntimeOnly())
helper_path = sys.argv[1]
sys.argv = [helper_path, "list"]
namespace = {"__name__": "__main__", "__file__": helper_path}
with open(helper_path, encoding="utf-8") as file:
    exec(compile(file.read(), helper_path, "exec"), namespace)
"""


def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    home = tmp_path / "home"
    notes = tmp_path / "notes"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(helper.creation_times, "index_path", lambda: tmp_path / "cache" / "index.json")
    monkeypatch.setattr(helper, "ROOTS", None)
    new_root = notes / "plans"
    legacy_root = home / ".claude" / "plans"
    for root in (new_root, legacy_root):
        root.mkdir(parents=True)
    return new_root, legacy_root


def _run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str) -> typing.Any:
    monkeypatch.setattr(sys, "argv", ["atk_serve_plans_remote_helper.py", *argv])
    assert helper.main() == 0
    return json.loads(capsys.readouterr().out)


def _b64(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def test_list_returns_listed_files_of_each_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    new_root, legacy_root = _isolate(monkeypatch, tmp_path)
    (new_root / "2026" / "10").mkdir(parents=True)
    (new_root / "ci").mkdir()
    for path in (
        new_root / "2026" / "10" / "07-計画-ab12.md",
        new_root / "2026" / "10" / "07-計画-ab12.bugs.md",
        new_root / "2026" / "10" / "07-計画-ab12.exec-review.tsv",
        new_root / "ci" / "ci-abc1234.exec-review.tsv",
        legacy_root / "07-作業-cd34.md",
        legacy_root / "07-作業-cd34.detail.md",
    ):
        path.write_text("本文\n", encoding="utf-8")

    entries = _run(monkeypatch, capsys, "list")

    assert sorted((entry["source_id"], entry["path"]) for entry in entries) == [
        (viewer_files.LEGACY_SOURCE_ID, "07-作業-cd34.md"),
        (viewer_files.NEW_SOURCE_ID, "2026/10/07-計画-ab12.md"),
        (viewer_files.NEW_SOURCE_ID, "ci/ci-abc1234.exec-review.tsv"),
    ]
    assert all(set(entry) == {"path", "name", "mtime_epoch", "ctime_epoch", "source_id"} for entry in entries)


def test_read_and_search_resolve_files_within_the_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    new_root, legacy_root = _isolate(monkeypatch, tmp_path)
    (new_root / "p.md").write_text("保存済みの本文\n", encoding="utf-8")
    (legacy_root / "p.md").write_text("作業中の本文\n", encoding="utf-8")

    read = _run(monkeypatch, capsys, "read", _b64(viewer_files.NEW_SOURCE_ID), _b64("p.md"))
    search = _run(monkeypatch, capsys, "search", _b64(viewer_files.LEGACY_SOURCE_ID), _b64("作業中"))

    assert base64.b64decode(read["data"]).decode("utf-8") == "保存済みの本文\n"
    assert search == {"paths": ["p.md"], "matches": [{"source_id": viewer_files.LEGACY_SOURCE_ID, "path": "p.md"}]}


@pytest.mark.parametrize("name", ("p.detail.md", "p.plan-review.tsv"))
def test_working_root_excludes_removed_attachments(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, name: str) -> None:
    _, legacy_root = _isolate(monkeypatch, tmp_path)
    (legacy_root / name).write_text("legacy\n", encoding="utf-8")

    response = helper._handle_request({"id": 1, "op": "read", "source_id": viewer_files.LEGACY_SOURCE_ID, "path": _b64(name)})

    assert response["ok"] is False
    assert response["error_type"] == "not_found"
    assert response["error"].startswith("FileNotFoundError")


@pytest.mark.parametrize("name", ("p.md", "p.bugs.md", "p.exec-review.tsv", "q.detail.md"))
def test_read_rpc_classifies_missing_files(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, name: str) -> None:
    root, _ = _isolate(monkeypatch, tmp_path)
    request = {"id": 1, "op": "read", "source_id": viewer_files.NEW_SOURCE_ID, "path": _b64(name)}
    missing = helper._handle_request(request)
    assert missing["ok"] is False and missing["error_type"] == "not_found"
    (root / name).write_text("本文", encoding="utf-8")
    found = helper._handle_request(request)
    assert found["ok"] is True
    assert base64.b64decode(found["data"]).decode("utf-8") == "本文"


def test_helper_imports_only_remote_runtime_dependencies(tmp_path: pathlib.Path) -> None:
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "USERPROFILE": str(tmp_path / "home"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "AGENT_TOOLKIT_PRIVATE_NOTES": str(tmp_path / "notes"),
    }
    env.pop("CLAUDE_CONFIG_DIR", None)

    completed = subprocess.run(
        [sys.executable, "-c", _RESTRICTED_RUNNER, str(_HELPER_PATH)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=env,
        timeout=60,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == []


@pytest.mark.parametrize("operation", ["read", "search"])
@pytest.mark.parametrize(
    ("error", "kind"),
    [(PermissionError, "permission_denied"), (FileNotFoundError, "not_found"), (TimeoutError, "timeout")],
)
def test_read_error_type_is_shared_by_rpc_and_single_command(monkeypatch, tmp_path, capsys, operation, error, kind):
    _isolate(monkeypatch, tmp_path)

    def fail(*_args):
        raise error("failure")

    monkeypatch.setattr(helper, f"_{operation}_payload", fail)
    monkeypatch.setattr(sys, "argv", [str(_HELPER_PATH), operation, ""])
    assert helper.main() == 0
    assert json.loads(capsys.readouterr().out)["error_type"] == kind
    assert helper._handle_request({"id": 1, "op": operation})["error_type"] == kind


class _Observer:
    def __init__(self) -> None:
        self.handlers: dict[str, typing.Any] = {}
        self.parents: dict[str, typing.Any] = {}

    def schedule(self, handler: typing.Any, path: str, *, recursive: bool, **_options: typing.Any) -> None:
        (self.handlers if recursive else self.parents)[path] = handler

    def unschedule(self, _watch: typing.Any) -> None:
        pass

    def start(self) -> None:
        pass


@pytest.mark.parametrize(
    ("source", "destination", "expected"),
    [
        ("old.md", "new.md", [("deleted", "old.md"), ("upsert", "new.md")]),
        ("old.md", "new.tmp", [("deleted", "old.md")]),
        ("old.tmp", "new.md", [("upsert", "new.md")]),
        ("old.tmp", "new.tmp", []),
    ],
)
def test_moved_file_leaves_no_old_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, source: str, destination: str, expected: list[tuple[str, str]]
) -> None:
    _, root = _isolate(monkeypatch, tmp_path)
    observer = _Observer()
    emitted: list[dict[str, typing.Any]] = []
    monkeypatch.setattr(watch_observer, "new_observer", lambda: observer)
    monkeypatch.setattr(helper, "_emit", emitted.append)
    stop = threading.Event()
    helper._start_observer(stop)
    stop.set()
    emitted.clear()
    handler = next(handler for path, handler in observer.handlers.items() if pathlib.Path(path) == root)
    (root / destination).write_text("本文\n", encoding="utf-8")
    handler.dispatch(watchdog.events.FileMovedEvent(str(root / source), str(root / destination)))
    assert [(payload["type"], payload["path"]) for payload in emitted] == expected


def test_serve_answers_after_a_request_that_is_not_an_object(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted: list[dict[str, typing.Any]] = []
    monkeypatch.setattr(helper, "_emit", emitted.append)
    monkeypatch.setattr(helper, "_start_observer", lambda _stop: None)
    monkeypatch.setattr(helper, "_wait_until_stopped", lambda stop, _observer: 0 if stop.wait() else 1)
    monkeypatch.setattr(sys, "stdin", io.StringIO('1\n[]\nnull\n{"id": 7, "op": "unknown"}\n'))
    assert helper._serve() == 0
    assert [(payload["id"], payload["ok"]) for payload in emitted] == [(-1, False)] * 3 + [(7, False)]


def test_change_during_the_first_scan_is_sent_after_the_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _, root = _isolate(monkeypatch, tmp_path)
    observer = _Observer()
    emitted: list[dict[str, typing.Any]] = []
    monkeypatch.setattr(watch_observer, "new_observer", lambda: observer)
    monkeypatch.setattr(helper, "_emit", emitted.append)
    old, new = root / "old.md", root / "new.md"
    old.write_text("本文\n", encoding="utf-8")
    scan = helper._scan_snapshot

    def renamed_after_scan():
        result = scan()
        old.rename(new)
        handler = next(handler for path, handler in observer.handlers.items() if pathlib.Path(path) == root)
        handler.dispatch(watchdog.events.FileMovedEvent(str(old), str(new)))
        return result

    monkeypatch.setattr(helper, "_scan_snapshot", renamed_after_scan)
    stop = threading.Event()
    helper._start_observer(stop)
    stop.set()
    assert [(payload["type"], payload.get("path")) for payload in emitted[:3]] == [
        ("snapshot", None),
        ("deleted", "old.md"),
        ("upsert", "new.md"),
    ]


def test_change_during_a_later_scan_is_sent_after_the_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _, root = _isolate(monkeypatch, tmp_path)
    late = root.with_name("wi-processing-lists")
    observer = _Observer()
    emitted: list[dict[str, typing.Any]] = []
    monkeypatch.setattr(watch_observer, "new_observer", lambda: observer)
    monkeypatch.setattr(helper, "_emit", emitted.append)
    stop = threading.Event()
    helper._start_observer(stop)
    stop.set()
    emitted.clear()
    scan = helper._scan_snapshot

    def written_after_scan():
        result = scan()
        (late / "new.md").write_text("本文\n", encoding="utf-8")
        observer.handlers[str(late)].dispatch(watchdog.events.FileCreatedEvent(str(late / "new.md")))
        return result

    monkeypatch.setattr(helper, "_scan_snapshot", written_after_scan)
    late.mkdir()
    observer.parents[str(late.parent)].dispatch(watchdog.events.DirCreatedEvent(str(late)))
    assert [(payload["type"], payload.get("path")) for payload in emitted] == [("snapshot", None), ("upsert", "new.md")]


@pytest.mark.real_observer
def test_records_in_a_root_made_after_the_connection_are_listed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _, plans_root = _isolate(monkeypatch, tmp_path)
    late = plans_root.with_name("wi-processing-lists")
    emitted: queue.Queue[dict[str, typing.Any]] = queue.Queue()
    monkeypatch.setattr(helper, "_emit", emitted.put)
    listed: set[str] = set()

    def listed_until(expected: set[str]) -> None:
        while listed != expected:
            payload = emitted.get()
            if payload["type"] == "snapshot":
                listed.clear()
                listed.update(entry["path"] for entry in payload["entries"])
            elif payload["type"] == "upsert":
                listed.add(payload["path"])
            elif payload["type"] == "deleted":
                listed.discard(payload["path"])

    def write(name: str) -> None:
        late.mkdir()
        (late / name).write_text("本文\n", encoding="utf-8")

    stop = threading.Event()
    observer = helper._start_observer(stop)
    try:
        assert emitted.get()["entries"] == []
        write("a.md")
        listed_until({"a.md"})
        late.rename(tmp_path / "moved")
        listed_until(set())
        write("b.md")
        listed_until({"b.md"})
    finally:
        stop.set()
        observer.stop()
        observer.join()


@pytest.mark.asyncio
async def test_receiver_lists_and_searches_the_same_records_as_local(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    root, _ = _isolate(monkeypatch, tmp_path)
    observer = _Observer()
    emitted: list[dict[str, typing.Any]] = []
    monkeypatch.setattr(watch_observer, "new_observer", lambda: observer)
    monkeypatch.setattr(helper, "_emit", emitted.append)

    async def runner(_host: str, operation: str, args: list[str]) -> str:
        assert operation == "search"
        return json.dumps(helper._search_payload(*args))

    empty = plans.RootSpec(source_id="empty", path=tmp_path / "empty", portable_path="empty")
    receiver = plans.create_context(roots=(empty,), hostname="receiver", remote_hosts=["ssh-host"], ssh_runner=runner)
    watcher = plans_remote.RemoteWatcher("ssh-host", receiver.state)
    local = plans.create_context(roots=viewer_files.default_root_specs(), hostname="local-host")

    async def assert_listed(*expected: str) -> None:
        for payload in emitted:
            await watcher._handle_event(payload)
        emitted.clear()
        for context in (receiver, local):
            assert sorted(entry.path for entry in await plans.all_entries(context)) == sorted(expected)
            found = await plans.search_entries(context, "表だけの語")
            assert found is not None
            assert sorted(entry.path for entry in found) == sorted(path for path in expected if path != "control.md")

    main, table, moved = root / "ci" / "p.md", root / "ci" / "p.exec-review.tsv", root / "ci" / "q.md"
    bugs = root / "ci" / "p.bugs.md"
    main.parent.mkdir()
    (root / "control.md").write_text("本文\n", encoding="utf-8")
    table.write_text("表だけの語\n", encoding="utf-8")
    stop = threading.Event()
    helper._start_observer(stop)
    stop.set()
    handler = next(handler for path, handler in observer.handlers.items() if pathlib.Path(path) == root)
    await assert_listed("control.md", "ci/p.exec-review.tsv")

    handler.dispatch(watchdog.events.FileModifiedEvent(str(table)))
    await assert_listed("control.md", "ci/p.exec-review.tsv")

    main.write_text("本文\n", encoding="utf-8")
    handler.dispatch(watchdog.events.FileCreatedEvent(str(main)))
    await assert_listed("control.md", "ci/p.md")

    handler.dispatch(watchdog.events.FileModifiedEvent(str(table)))
    bugs.write_text("本文\n", encoding="utf-8")
    handler.dispatch(watchdog.events.FileCreatedEvent(str(bugs)))
    assert [payload["type"] for payload in emitted] == ["deleted", "deleted"]
    await assert_listed("control.md", "ci/p.md")

    main.rename(moved)
    moved.write_text("表だけの語\n", encoding="utf-8")
    handler.dispatch(watchdog.events.FileMovedEvent(str(main), str(moved)))
    await assert_listed("control.md", "ci/p.exec-review.tsv", "ci/q.md")

    moved.rename(main)
    handler.dispatch(watchdog.events.FileMovedEvent(str(moved), str(main)))
    await assert_listed("control.md", "ci/p.md")

    main.unlink()
    handler.dispatch(watchdog.events.FileDeletedEvent(str(main)))
    await assert_listed("control.md", "ci/p.exec-review.tsv")


@pytest.mark.asyncio
async def test_attachments_sent_by_an_older_helper_stay_out_of_the_list(tmp_path: pathlib.Path) -> None:
    empty = plans.RootSpec(source_id="empty", path=tmp_path / "empty", portable_path="empty")
    receiver = plans.create_context(roots=(empty,), hostname="receiver", remote_hosts=["ssh-host"])
    watcher = plans_remote.RemoteWatcher("ssh-host", receiver.state)
    for name in ("p.md", "p.exec-review.tsv", "p.bugs.md", "q.exec-review.tsv", "r.exec-review.tsv", "r.md"):
        await watcher._handle_event({"type": "upsert", "path": name, "name": name, "mtime_epoch": 1.0, "ctime_epoch": 1.0})
    assert sorted(entry.path for entry in await plans.all_entries(receiver)) == ["p.md", "q.exec-review.tsv", "r.md"]
