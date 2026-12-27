# /// script
# requires-python = ">=3.15"
# dependencies = ["platformdirs>=4.0", "watchdog>=6.0.0,!=7.0.0"]
# ///

import base64
import json
import pathlib
import socket
import sys
import threading
import time
import typing

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from agent_toolkit._plan import (  # noqa: E402
    creation_times,
    locations,
    viewer_files,
)

ROOTS: tuple[viewer_files.RootSpec, ...] | None = None


def _root_specs() -> tuple[viewer_files.RootSpec, ...]:
    if ROOTS is not None:
        return ROOTS
    return viewer_files.default_root_specs()


_PING_INTERVAL_SEC = 30.0

# 標準出力への書き込みは観測スレッドとRPC応答スレッドの双方から発生し得る。
# print内のwrite/flushが分割されると行JSONが破損するため、emit側で排他する。 pyfltr: allow-comment(判断の理由)
_STDOUT_LOCK = threading.Lock()


def _host_info() -> dict[str, str]:
    """`root`は作業中の計画ルート（`~/.claude/plans`）とし、正規化は`viewer_files.host_info`が定める（クライアント側
    `copySelectedPath`が`root`・`home`を`/`区切り前提で解析するため）。 pyfltr: allow-comment(連動先)
    """
    return viewer_files.host_info(locations.working_plans_root().resolve())


def _scan_snapshot() -> tuple[list[dict[str, typing.Any]], dict[str, dict[str, typing.Any]], dict[str, dict[str, str]]]:
    entries: list[dict[str, typing.Any]] = []
    root_info: dict[str, dict[str, typing.Any]] = {}
    root_status: dict[str, dict[str, str]] = {}
    host = socket.gethostname()
    for spec in _root_specs():
        root_info[spec.source_id] = viewer_files.root_info(spec)
        warning: str | None = spec.warning
        if warning is None:
            items, warning = viewer_files.scan_root(
                spec.path, host, spec.source_id, migrate_legacy_ctime=spec.migrate_legacy_ctime
            )
            for item in items:
                if spec.source_id:
                    item["source_id"] = spec.source_id
                entries.append(item)
        root_status[spec.source_id] = viewer_files.root_status(warning)
    return entries, root_info, root_status


def _scan_entries() -> list[dict[str, typing.Any]]:
    entries, _, _ = _scan_snapshot()
    return entries


def _resolve_target(source_or_rel_b64: str, rel_b64: str | None = None) -> pathlib.Path:
    if rel_b64 is None:
        source_id = ""
        rel_b64 = source_or_rel_b64
    else:
        source_id = base64.b64decode(source_or_rel_b64).decode("utf-8")
    rel = base64.b64decode(rel_b64).decode("utf-8")
    rel_path = pathlib.PurePosixPath(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise ValueError("invalid relative path")
    specs = _root_specs()
    candidates = [spec for spec in specs if spec.source_id == source_id] if source_id else specs
    matches = [
        target
        for spec in candidates
        if (target := viewer_files.resolve_under_root(spec.path, rel, spec.source_id, strict_io=True)) is not None
    ]
    if len(matches) != 1:
        if len(matches) > 1:
            raise ValueError("source is required")
        raise FileNotFoundError(rel)
    return matches[0]


def _read_payload(source_or_rel_b64: str, rel_b64: str | None = None) -> dict[str, typing.Any]:
    target = _resolve_target(source_or_rel_b64, rel_b64)
    return {"data": base64.b64encode(target.read_bytes()).decode("ascii")}


def _search_payload(query_b64: str, source_id: str | None = None) -> dict[str, typing.Any]:
    query = base64.b64decode(query_b64).decode("utf-8")
    matched: list[str] = []
    matches: list[dict[str, str]] = []
    specs = [spec for spec in _root_specs() if source_id in (None, "") or spec.source_id == source_id]
    for spec in specs:
        for rel in viewer_files.search_root(spec.path, query, spec.source_id, strict_io=True):
            matched.append(rel)
            matches.append({"source_id": spec.source_id, "path": rel})
    payload: dict[str, typing.Any] = {"paths": sorted(matched)}
    if len(specs) > 1 or any(item["source_id"] for item in matches):
        payload["matches"] = sorted(matches, key=lambda item: (item["source_id"], item["path"]))
    return payload


def _list_files() -> None:
    json.dump(_scan_entries(), sys.stdout, ensure_ascii=False)


def _read_file(source_or_rel_b64: str, rel_b64: str | None = None) -> None:
    json.dump(_read_payload(source_or_rel_b64, rel_b64), sys.stdout, ensure_ascii=False)


def _emit(payload: dict[str, typing.Any]) -> None:

    line = json.dumps(payload, ensure_ascii=False)
    with _STDOUT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _start_observer(stop_event: threading.Event) -> typing.Any:
    """行プロトコル（行区切りJSON）:
    - {"type":"snapshot","entries":[{"path":..., "name":..., "mtime_epoch":..., "ctime_epoch":...}, ...],
    "host_info":{"root":..., "home":..., "os_type":..., "os_name":...}}
    - {"type":"upsert","path":..., "name":..., "mtime_epoch":..., "ctime_epoch":...}
    - {"type":"deleted","path":...}
    - {"type":"ping"}  ※30秒間隔。
    SSHの切断後は書き込みがSIGPIPEを起こすため、生存確認に使う pyfltr: allow-comment(外部制約)
    """
    import watchdog.events
    from agent_toolkit._common import root_watches, watch_observer

    watched_types = (
        watchdog.events.FileCreatedEvent,
        watchdog.events.FileModifiedEvent,
        watchdog.events.FileDeletedEvent,
        watchdog.events.FileMovedEvent,
    )

    specs = _root_specs()
    # `agent_toolkit/_atk/serve/plans/remote.py`の`_handle_snapshot`は一覧を置き換えるため、走査中の変更は後に送る。
    # pyfltr: allow-comment(連動先)
    held: list[dict[str, typing.Any]] | None = None
    held_lock = threading.Lock()
    snapshot_lock = threading.Lock()

    def publish(payload: dict[str, typing.Any]) -> None:
        with held_lock:
            if held is not None:
                held.append(payload)
                return
        _emit(payload)

    class Handler(watchdog.events.FileSystemEventHandler):
        def __init__(self, spec: viewer_files.RootSpec) -> None:
            super().__init__()
            self.spec = spec

        def on_any_event(self, event: typing.Any) -> None:
            if not isinstance(event, watched_types):
                return
            if event.is_directory:
                return
            src = pathlib.Path(str(event.src_path))
            if isinstance(event, watchdog.events.FileMovedEvent):
                dest = pathlib.Path(str(event.dest_path))
                if self._is_target(src):
                    self._emit_deleted(src)
                if self._is_target(dest):
                    self._emit_upsert(dest)
                return
            if not self._is_target(src):
                return
            if isinstance(event, watchdog.events.FileDeletedEvent):
                self._emit_deleted(src)
                return
            self._emit_upsert(src)

        def _is_target(self, path: pathlib.Path) -> bool:
            return viewer_files.is_target_path(path, self.spec.path, self.spec.source_id)

        def _emit_deleted(self, path: pathlib.Path) -> None:
            payload = {"type": "deleted", "path": path.relative_to(self.spec.path).as_posix()}
            if self.spec.source_id:
                payload["source_id"] = self.spec.source_id
            publish(payload)

        def _emit_upsert(self, path: pathlib.Path) -> None:
            try:
                st = path.stat()
            except OSError as e:
                sys.stderr.write(f"warn: stat failed for {path}: {e}\n")
                return
            rel = path.relative_to(self.spec.path).as_posix()

            resolved = creation_times.update_creation_time_index(
                socket.gethostname(),
                self.spec.path,
                {rel: creation_times.observed_creation_epoch(st)},
                prune=False,
                migrate_legacy=viewer_files.migrates_legacy_ctime(self.spec.source_id, self.spec.migrate_legacy_ctime),
            )
            payload = {
                "type": "upsert",
                "path": rel,
                "name": path.name,
                "mtime_epoch": st.st_mtime,
                "ctime_epoch": resolved[rel],
            }
            if self.spec.source_id:
                payload["source_id"] = self.spec.source_id
            publish(payload)

    def ping_loop() -> None:
        while not stop_event.wait(_PING_INTERVAL_SEC):
            try:
                _emit({"type": "ping"})
            except BrokenPipeError:
                stop_event.set()
                return

    def send_snapshot() -> None:
        nonlocal held
        with snapshot_lock:
            with held_lock:
                held = held if held is not None else []
            entries, root_info, root_status = _scan_snapshot()
            failures = dict(watches.failures())
            if start_error is not None:
                failures = {spec.path: start_error for spec in specs if spec.path.is_dir()} | failures
            for spec in specs:
                if (error := failures.get(spec.path)) is not None:
                    root_status[spec.source_id] = viewer_files.root_status(f"ルートの監視に失敗しました: {error}")
            _emit(
                {
                    "type": "snapshot",
                    "entries": entries,
                    "host_info": _host_info(),
                    "root_info": root_info,
                    "root_status": root_status,
                }
            )
            with held_lock:
                for payload in held or ():
                    _emit(payload)
                held = None

    # 後からできた保存先は、監視を付ける前に置かれた記録もあるため、一覧の全件を送り直す。 pyfltr: allow-comment(判断の理由)
    watches = root_watches.RootWatches({spec.path: Handler(spec) for spec in specs if spec.warning is None}, send_snapshot)
    observer = watch_observer.new_observer()
    start_error: OSError | None = None
    try:
        watches.attach(observer)
        observer.start()
    except OSError as error:
        start_error = error
    else:
        watches.recheck()
    send_snapshot()

    ping_thread = threading.Thread(target=ping_loop, daemon=True)
    ping_thread.start()
    return observer


def _wait_until_stopped(stop_event: threading.Event, observer: typing.Any) -> int:
    try:
        while not stop_event.is_set():
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        if observer.is_alive():
            observer.stop()
            observer.join()
    return 0


def _handle_request(req: typing.Any) -> dict[str, typing.Any]:
    if not isinstance(req, dict) or not isinstance(req_id := req.get("id"), int):
        return {"type": "response", "id": -1, "ok": False, "error": "invalid request"}
    op = req.get("op")
    try:
        if op == "read":
            source_id = str(req.get("source_id", ""))
            path_b64 = str(req.get("path", ""))
            if source_id:
                source_b64 = base64.b64encode(source_id.encode("utf-8")).decode("ascii")
                payload = _read_payload(source_b64, path_b64)
            else:
                payload = _read_payload(path_b64)
            return {"type": "response", "id": req_id, "ok": True, **payload}
        if op == "search":
            source_id = str(req.get("source_id", "")) or None
            payload = _search_payload(str(req.get("query", "")), source_id)
            return {"type": "response", "id": req_id, "ok": True, **payload}
        return {"type": "response", "id": req_id, "ok": False, "error": f"unknown op: {op}"}
    except (FileNotFoundError, PermissionError, TimeoutError) as error:
        return {"type": "response", "id": req_id, "ok": False, **_read_failure(error)}
    except Exception as e:  # noqa: BLE001  # RPC境界。失敗を応答の`error`へ変換する
        return {"type": "response", "id": req_id, "ok": False, "error": f"{type(e).__name__}: {e}"}


def _serve() -> int:
    stop_event = threading.Event()
    observer = _start_observer(stop_event)

    def reader_loop() -> None:

        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as e:
                _emit({"type": "response", "id": -1, "ok": False, "error": f"json: {e}"})
                continue
            try:
                _emit(_handle_request(req))
            except BrokenPipeError:
                stop_event.set()
                return
        stop_event.set()

    reader_thread = threading.Thread(target=reader_loop, daemon=True)
    reader_thread.start()
    return _wait_until_stopped(stop_event, observer)


def _read_failure(error: OSError) -> dict[str, str]:
    kind = (
        "not_found"
        if isinstance(error, FileNotFoundError)
        else ("permission_denied" if isinstance(error, PermissionError) else "timeout")
    )
    return {"error_type": kind, "error": f"{type(error).__name__}: {error}"}


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("missing operation\n")
        return 2

    creation_times.cleanup_creation_time_temporaries()
    globals()["ROOTS"] = _root_specs()
    op = sys.argv[1]
    if op == "list":
        _list_files()
        return 0
    if op == "read":
        if len(sys.argv) < 3:
            sys.stderr.write("missing path\n")
            return 2
        try:
            if len(sys.argv) >= 4:
                _read_file(sys.argv[2], sys.argv[3])
            else:
                _read_file(sys.argv[2])
        except (FileNotFoundError, PermissionError, TimeoutError) as error:
            json.dump(_read_failure(error), sys.stdout)
        return 0
    if op == "search":
        if len(sys.argv) < 3:
            sys.stderr.write("missing query\n")
            return 2
        if len(sys.argv) >= 4:
            source_id = base64.b64decode(sys.argv[2]).decode("utf-8")
            query_b64 = sys.argv[3]
        else:
            source_id = None
            query_b64 = sys.argv[2]
        try:
            payload = _search_payload(query_b64, source_id)
        except (FileNotFoundError, PermissionError, TimeoutError) as error:
            payload = _read_failure(error)
        json.dump(payload, sys.stdout, ensure_ascii=False)
        return 0
    if op == "serve":
        return _serve()
    sys.stderr.write(f"unknown operation: {op}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
