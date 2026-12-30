from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import os
import pathlib
import sys
import threading
import time
from collections.abc import Callable

UNAVAILABLE = 3

COUNT_KEYS = ("open", "open_import", "open_proc", "list", "list_import", "list_proc", "list_entries", "spawn")

_counts: list[dict[str, float]] = []
_inside = threading.local()


def _proc_kind(value: object) -> str | None:
    try:
        text = os.fsdecode(value) if isinstance(value, (str, bytes, os.PathLike)) else ""
    except TypeError, ValueError:
        return None
    if text != "/proc" and not text.startswith("/proc/"):
        return None
    own = (f"/proc/{os.getpid()}", "/proc/self", "/proc/thread-self")
    if any(text == prefix or text.startswith(prefix + "/") for prefix in own):
        return "self"
    return "host"


def _entries(value: object) -> int:
    if getattr(_inside, "active", False) or not isinstance(value, (str, bytes, os.PathLike)):
        return 0
    _inside.active = True
    try:
        return len(os.listdir(value))
    except OSError:
        return 0
    finally:
        _inside.active = False


def _from_import() -> bool:
    try:
        name = sys._getframe(2).f_code.co_filename.replace("\\", "/")
        return name.startswith("<frozen importlib") or "/importlib/metadata/" in name
    except ValueError:
        return False


def _hook(event: str, args: tuple[object, ...]) -> None:
    if not _counts or getattr(_inside, "active", False):
        return
    counts = _counts[-1]
    if event == "open":
        kind = _proc_kind(args[0]) if args else None
        default = "open_import" if _from_import() else "open"
        counts[{"host": "open_proc", "self": "open_proc_self"}.get(kind or "", default)] += 1
    elif event in ("os.listdir", "os.scandir"):
        target = args[0] if args else None
        kind = _proc_kind(target)
        if kind == "self":
            counts["list_proc_self"] += 1
            return
        if kind == "host":
            counts["list"] += 1
            counts["list_proc"] += 1
        elif _from_import():
            counts["list_import"] += 1
        else:
            counts["list"] += 1
            counts["list_entries"] += _entries(target) if target is not None else _entries(".")
    elif event in ("subprocess.Popen", "os.posix_spawn", "os.fork", "os.exec", "os.system", "os.spawn"):
        counts["spawn"] += 1


def _io() -> dict[str, float]:
    values: dict[str, float] = {"cpu_seconds": time.process_time()}
    try:
        import psutil  # noqa: PLC0415

        io = psutil.Process().io_counters()
    except ImportError, OSError, AttributeError:
        return values
    values.update(
        read_ops=io.read_count,
        write_ops=io.write_count,
        read_bytes=getattr(io, "read_chars", io.read_bytes),
        write_bytes=getattr(io, "write_chars", io.write_bytes),
    )
    return values


@contextlib.contextmanager
def _counting():
    counts: dict[str, float] = dict.fromkeys((*COUNT_KEYS, "open_proc_self", "list_proc_self"), 0)
    gc.collect()
    before = _io()
    _counts.append(counts)
    try:
        yield counts
    finally:
        _counts.pop()
        after = _io()
        counts.update({key: round(after[key] - before[key], 6) for key in after if key in before})


def _write(path: pathlib.Path, text: str = "{}\n", *, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _shared_state(state: pathlib.Path, size: int) -> None:
    for index in range(size):
        _write(state / "agents-server" / f"00000000-0000-4000-9000-{index:012d}" / "root.json")
        _write(state / "agents-server" / "sessions" / f"00000000-0000-4000-9000-{index:012d}.json")
        _write(state / "hook-sessions" / f"session-00000000-0000-4000-8000-{index:012d}.json")


def session_end(workdir: pathlib.Path, size: int) -> dict[str, object]:
    from agent_toolkit._common import session_state  # noqa: PLC0415
    from agent_toolkit._hooks import session_end_cleanup  # noqa: PLC0415

    own = "00000000-0000-4000-8000-ffffffffffff"
    own_path = session_state.state_path(own)
    _shared_state(own_path.parent.parent, size)
    session_state.update_state(own, lambda current: {**current, "probe": 1})

    def payload(reason: str) -> str:
        return json.dumps({"session_id": own, "reason": reason, "hook_event_name": "SessionEnd", "cwd": str(workdir)})

    session_end_cleanup.main(payload("other"))
    with _counting() as counts:
        session_end_cleanup.main(payload("other"))
    kept = own_path.exists()
    session_end_cleanup.main(payload("clear"))
    return {
        "counts": counts,
        "checks": {"通常の終了は自会話の状態を残す": kept, "clearは自会話の状態を消す": not own_path.exists()},
    }


def lifetime(workdir: pathlib.Path, size: int) -> dict[str, object]:
    del workdir, size
    try:
        from agent_toolkit._agents_server import lifetime as module  # noqa: PLC0415

        members = vars(module)
        guard = members["ServerLifetime"]()
    except ImportError, KeyError:
        sys.exit(UNAVAILABLE)
    os.close(guard._stdin_fd)
    guard._stdin_poll = None
    guard._pipe_closed = None
    checks = []
    original = guard._parent_gone

    def parent_gone() -> bool:
        checks.append(1)
        return original()

    guard._parent_gone = parent_gone
    seconds = 2.0
    with _counting() as counts:
        guard._thread.start()
        time.sleep(seconds)
        guard._finished.set()
        guard._thread.join()
    with contextlib.suppress(Exception):
        guard._process_pins.close()
    return {
        "counts": counts,
        "checks": {"親の確認を0.1秒ごとに続けた": len(checks) >= seconds / members["POLL_INTERVAL"] * 0.7},
        "seconds": seconds,
    }


def managed_temp_startup(workdir: pathlib.Path, size: int) -> dict[str, object]:
    import datetime  # noqa: PLC0415

    from agent_toolkit import atk  # noqa: PLC0415
    from agent_toolkit._atk import managed_temp  # noqa: PLC0415

    os.environ.pop("AGENT_TOOLKIT_DISABLE_AUTOMATIC_SWEEP", None)

    now = datetime.datetime.now(datetime.UTC)
    pending_ns = int((now - datetime.timedelta(days=6)).timestamp() * 1_000_000_000)
    expired_ns = int((now - datetime.timedelta(days=30)).timestamp() * 1_000_000_000)
    targets = [pathlib.Path(managed_temp.create_managed_temp(f"probe-{index:04d}")) for index in range(size)]
    expired = pathlib.Path(managed_temp.create_managed_temp("probe-expired"))
    for target, stamp in [*((target, pending_ns) for target in targets), (expired, expired_ns)]:
        for path in (target, *target.rglob("*")):
            # Windowsはリンク自身の時刻を変えられないため、リンクは据え置く。 pyfltr: allow-comment(外部制約)
            if os.utime in os.supports_follow_symlinks:
                os.utime(path, ns=(stamp, stamp), follow_symlinks=False)
            elif not path.is_symlink():
                os.utime(path, ns=(stamp, stamp))
    home = workdir / "home"
    home.mkdir(exist_ok=True)

    def invoke() -> None:
        with contextlib.suppress(SystemExit), contextlib.redirect_stdout(sys.stderr):
            atk.main(["config", "set", "session_review_auto_start", "false"], home=home, now=now)

    invoke()
    with _counting() as counts:
        invoke()
    deadline = time.monotonic() + 30
    while expired.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    return {
        "counts": counts,
        "checks": {
            "期限前の管理対象を残した": all(target.exists() for target in targets),
            "期限を過ぎた管理対象を回収した": not expired.exists(),
        },
    }


def _place_serve_records(workdir: pathlib.Path, size: int) -> tuple[pathlib.Path, set[str]]:
    from agent_toolkit._common import session_registry  # noqa: PLC0415

    home, notes = workdir / "home", workdir / "notes"
    stamp = time.time() - 3600
    placed: set[str] = set()

    def put(path: pathlib.Path, text: str) -> None:
        _write(path, text, mtime=stamp)
        placed.add(os.path.realpath(path))

    for index in range(size):
        session = f"00000000-0000-4000-9000-{index:012d}"
        kind = "uwi" if index % 2 else "awi"
        put(
            notes / "2026" / "10" / f"20261001-{index:06d}-001.md",
            f"---\ntarget_repo: github.com/example/repo\ntype: {kind}\nstate: inbox\n---\n\n## 質問\n\n{index}\n\n## 回答\n\n",
        )
        put(session_registry.registry_directory() / f"{session}.json", "{}\n")
        put(home / ".claude" / "plans" / f"plan-{index:04d}.md", f"# 計画 {index}\n")
        user = {"type": "user", "cwd": str(workdir), "sessionId": session, "message": {"role": "user", "content": "依頼"}}
        put(home / ".claude" / "projects" / "project" / f"{session}.jsonl", json.dumps(user) + "\n")
        answer = {"step_type": "PLANNER_RESPONSE", "timestamp": "2026-10-01T00:00:00+00:00"}
        put(
            home / ".codex" / "sessions" / "2026" / "10" / "01" / f"rollout-2026-10-01T00-00-00-{session}.jsonl",
            json.dumps({"type": "session_meta", "payload": {"id": session, "cwd": str(workdir)}}) + "\n",
        )
        logs = home / ".gemini" / "antigravity-cli" / "brain" / session / ".system_generated" / "logs"
        put(logs / "transcript_full.jsonl", json.dumps(answer) + "\n")
    # 監視する場所が無いと親の`.codex`を見張り、利用枠の照会で動く`codex`がそこへディレクトリを作った時に、一覧を全件読み直す。
    # pyfltr: allow-comment(外部制約)
    (home / ".codex" / "archived_sessions").mkdir()
    return notes, placed


def serve_idle(workdir: pathlib.Path, size: int) -> dict[str, object]:
    import logging  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    notes, placed = _place_serve_records(workdir, size)
    os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"] = str(notes)
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        os.environ.pop(name, None)
    remote = workdir / "remote.git"
    for command in (
        ["init", "-q", "--bare", "-b", "main", str(remote)],
        ["init", "-q", "-b", "main", str(notes)],
        ["-C", str(notes), "remote", "add", "origin", str(remote)],
        ["-C", str(notes), "add", "-A"],
        ["-C", str(notes), "commit", "-qm", "fixture"],
        ["-C", str(notes), "push", "-qu", "origin", "main"],
    ):
        subprocess.run(["git", *command], check=True)  # noqa: S603, S607

    from agent_toolkit._atk import serve_config as config  # noqa: PLC0415
    from agent_toolkit._atk.serve import app as serve_app  # noqa: PLC0415
    from agent_toolkit._atk.serve import runtime, state, web_push  # noqa: PLC0415
    from agent_toolkit._atk.serve.plans import views  # noqa: PLC0415
    from agent_toolkit._atk.wi import background_sync, entry_index, readiness  # noqa: PLC0415
    from agent_toolkit._common import payg_budget  # noqa: PLC0415

    # 試験の環境は裏の同期を止めている。この測定では、送受信先の一時のリポジトリを照会させる。
    # pyfltr: allow-comment(判断の理由)
    os.environ.pop(background_sync.DISABLE_BACKGROUND_SYNC_ENV, None)

    vars(payg_budget)["SPEND_CACHE_SECONDS"] = 0.0
    vars(runtime)["_BACKGROUND_SYNC_INTERVAL_SECONDS"] = 0.2
    vars(entry_index)["_RESCAN_SECONDS"] = 0.2
    vars(web_push)["_SCAN_INTERVAL_SECONDS"] = 0.2
    logging.disable(logging.CRITICAL)
    timing = workdir / "timing.jsonl"
    opened: list[str] = []

    def observe(event: str, args: tuple[object, ...]) -> None:
        if event == "open" and isinstance(args[0], (str, os.PathLike)) and os.path.realpath(args[0]) in placed:
            opened.append(os.fspath(args[0]))

    sys.addaudithook(observe)
    calls = {"readiness": 0, "plan_scan": 0}

    def count(owner: object, name: str, key: str, counted: Callable[..., bool] = lambda *_args, **_kwargs: True) -> None:
        original = getattr(owner, name)

        def counting(*args: object, **kwargs: object) -> object:
            calls[key] += counted(*args, **kwargs)
            return original(*args, **kwargs)

        setattr(owner, name, counting)

    count(readiness, "calculate_readiness", "readiness")
    count(views, "scan_files", "plan_scan", lambda root, *_args, **_kwargs: root.is_dir())

    def recorded(*texts: str) -> int:
        written = timing.read_text(encoding="utf-8") if timing.exists() else ""
        return sum(map(written.count, texts))

    synced = ('"pulled"', '"fresh"')

    async def until(count: int, *texts: str) -> None:
        async with asyncio.timeout(60):
            while recorded(*texts) < count:
                await asyncio.sleep(0.02)

    screens = (
        "/api/settings",
        "/api/usage",
        "/api/agents/list",
        "/api/process-loop/status",
        "/api/entries",
        "/api/sessions/list",
        "/api/review-records/files",
    )

    async def scenario() -> tuple[dict[str, float], dict[str, int], int, int]:
        current = state.ServeState(notes)
        app = serve_app.create_app(notes, config.ServeConfig("127.0.0.1", 28766), current, timing_log_path=timing)
        async with current:
            await app.startup()
            try:
                client = app.test_client()
                statuses = {path: (await client.get(path)).status_code for path in screens}
                loop_status = "/api/process-loop/status"
                async with asyncio.timeout(30):
                    while statuses[loop_status] == 503:
                        await asyncio.sleep(0.1)
                        statuses[loop_status] = (await client.get(loop_status)).status_code
                await until(1, "index-text-preload")
                await until(1, *synced)
                sessions = app.config["SESSIONS_CONTEXT"].state
                async with asyncio.timeout(30):
                    while (await client.get("/api/sessions/list")).status_code != 200 or sessions.local_rescan_running:
                        await asyncio.sleep(0.02)
                before, started, cpu = recorded(*synced), len(opened), time.process_time()
                calls["plan_scan"] = 0
                for _ in range(2):
                    for path in screens:
                        statuses[path] = max(statuses[path], (await client.get(path)).status_code)
                calls["readiness"] = 0
                statuses["/api/uwi-notices"] = (await client.get("/api/uwi-notices")).status_code
                await until(recorded(*synced) + 3, *synced)
                counts = {"open": float(len(opened) - started), "cpu_seconds": time.process_time() - cpu, **calls}
                return counts, statuses, recorded(*synced) - before, started
            finally:
                current.request_shutdown()
                await app.shutdown()

    counts, statuses, cycles, started = asyncio.run(scenario())
    return {
        "counts": counts,
        "checks": {
            "起動の時は置いたファイルを読んだ": started >= size,
            "定期のGit同期が3回終わった": cycles >= 3,
            **{f"{path}が応答した（{status}）": status == 200 for path, status in statuses.items()},
        },
    }


def serve_progress(workdir: pathlib.Path, size: int) -> dict[str, object]:
    import base64  # noqa: PLC0415
    import random  # noqa: PLC0415

    notes, _ = _place_serve_records(workdir, size)
    os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"] = str(notes)
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        os.environ.pop(name, None)
    stamp = time.time() - 3600
    paths = sorted(notes.glob("*/*/*.md"))
    records = sorted((workdir / "home" / ".claude" / "projects").glob("*/*.jsonl"))
    contents = random.Random(0)  # noqa: S311

    def content() -> str:
        return base64.b64encode(contents.randbytes(16384)).decode()

    def answer(record: pathlib.Path) -> str:
        text = [{"type": "text", "text": content()}]
        row = {"type": "assistant", "sessionId": record.stem, "message": {"role": "assistant", "content": text}}
        return record.read_text(encoding="utf-8") + json.dumps(row) + "\n"

    for path in paths:
        _write(path, path.read_text(encoding="utf-8") + content(), mtime=stamp)
    for record in records:
        _write(record, answer(record), mtime=stamp)

    from agent_toolkit._atk import serve_config as config  # noqa: PLC0415
    from agent_toolkit._atk.serve import app as serve_app  # noqa: PLC0415
    from agent_toolkit._atk.serve import session_costs, session_watch, sessions_local, state  # noqa: PLC0415
    from agent_toolkit._atk.wi import entry_index, entry_store  # noqa: PLC0415
    from agent_toolkit._common import file_times, state_paths  # noqa: PLC0415

    # 置いた直後のファイルの本文も、時間がたったファイルと同じように保存させる。 pyfltr: allow-comment(判断の理由)
    vars(file_times)["settled"] = lambda *_args, **_kwargs: True
    vars(entry_index)["_RESCAN_SECONDS"] = 0.2
    vars(entry_index)["_SAVE_INTERVAL_SEC"] = 0.0
    session_watch.RecordSummaryIndex._SAVE_INTERVAL_SEC = 0.0
    vars(sessions_local)["LOCAL_LIST_REUSE_SEC"] = 0.2
    vars(session_costs)["_FLUSH_INTERVAL_SEC"] = 0.2
    conversations = [state_paths.state_dir() / "serve" / name for name in ("session-summaries.json", "session-costs.json")]
    timing = workdir / "timing.jsonl"
    saves: list[bool] = []
    original = entry_index.EntryIndex._save_if_due

    def save(index: entry_index.EntryIndex) -> None:
        original(index)
        saves.append(True)

    setattr(entry_index.EntryIndex, "_save_if_due", save)  # noqa: B010

    async def scenario() -> float:
        current = state.ServeState(notes)
        app = serve_app.create_app(notes, config.ServeConfig("127.0.0.1", 28766), current, timing_log_path=timing)
        async with current:
            await app.startup()
            try:
                client = app.test_client()

                async def found(word: str) -> bool:
                    answer = await (await client.get(f"/api/entries?status=inbox&q={word}")).get_json()
                    return len(answer["entries"]) == 1

                async def conversations_saved() -> None:
                    expected = [(json.dumps(str(record)), str(record.stat().st_size)) for record in records]
                    while True:
                        await client.get("/api/sessions/list")
                        saved = [path.read_text(encoding="utf-8") if path.exists() else "" for path in conversations]
                        if all(name in text and size in text for text in saved for name, size in expected):
                            return
                        await asyncio.sleep(0.1)

                async with asyncio.timeout(90):
                    await conversations_saved()
                    while not timing.exists() or "index-text-preload" not in timing.read_text(encoding="utf-8"):
                        await asyncio.sleep(0.02)
                    before = _io()["write_bytes"]
                    _write(paths[0], paths[0].read_text(encoding="utf-8") + "\nchanged-word\n", mtime=stamp + 1)
                    while not await found("changed-word"):
                        await asyncio.sleep(0.02)
                    _write(records[0], answer(records[0]), mtime=stamp + 1)
                    await conversations_saved()
                    done = len(saves)
                    while len(saves) < done + 2:
                        await asyncio.sleep(0.1)
                        await found("changed-word")
                return _io()["write_bytes"] - before
            finally:
                current.request_shutdown()
                await app.shutdown()

    written = asyncio.run(scenario())
    saved, _texts = entry_store.EntryStore(entry_index.default_cache_path()).load()
    return {
        "counts": {"write_bytes": written},
        "checks": {
            "全てのWIを索引へ保存した": all(
                str(path.resolve()) in saved and saved[str(path.resolve())].has_text for path in paths
            )
        },
    }


SCENARIOS = {
    "serve_idle": serve_idle,
    "serve_progress": serve_progress,
    "session_end": session_end,
    "lifetime": lifetime,
    "managed_temp_startup": managed_temp_startup,
}

# 数える仕事の内容を変えた時だけ上げる。番号が違うバージョンとは比べない。関数の移動や改名では上げない（上げると比較が抜ける）。
# pyfltr: allow-comment(判断の理由)
CONTENT_NUMBERS = {"serve_idle": 2, "serve_progress": 1, "session_end": 1, "lifetime": 1, "managed_temp_startup": 1}


def prepare_fake_environment(runtime: pathlib.Path, python: pathlib.Path) -> None:
    from agent_toolkit._common import plugin_environment  # noqa: PLC0415

    root = pathlib.Path(sys.path[0]).resolve()
    environment = {**os.environ, plugin_environment.RUNTIME_DATA_ENV: str(runtime)}
    selected = plugin_environment.project_environment(root, environment)
    source = python.parent.parent
    selected.mkdir(parents=True, exist_ok=True)
    (selected / "pyvenv.cfg").write_text((source / "pyvenv.cfg").read_text(encoding="utf-8"), encoding="utf-8")
    for relative in ("bin", "lib"):
        target = selected / relative
        if not target.exists():
            target.symlink_to(source / relative, target_is_directory=True)
    ready = getattr(plugin_environment, "_READY_FILE", None)
    if ready is not None:
        (selected / ready).write_text("ready\n", encoding="utf-8")
    elif hasattr(plugin_environment, "publish_prepared_environment"):
        plugin_environment.publish_prepared_environment(root, environment)


def main() -> int:
    tree, name, workdir, size = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3]), int(sys.argv[4])
    sys.path.insert(0, tree)
    if name == "prepare_fake_environment":
        prepare_fake_environment(workdir, pathlib.Path(sys.executable))
        return 0
    sys.addaudithook(_hook)
    result = SCENARIOS[name](workdir, size)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
