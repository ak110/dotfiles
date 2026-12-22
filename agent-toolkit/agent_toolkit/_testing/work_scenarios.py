"""性能回帰検査の同一プロセスのシナリオ。旧版と現行版のどちらのソースでも動くよう、単独のスクリプトとして起動する。

使い方: `python work_scenarios.py <agent-toolkitのディレクトリ> <シナリオ> <作業ディレクトリ> <件数>`
指定したソースの`agent_toolkit`を読み込み、準備は数えずに行い、測る操作の仕事量だけを監査フックで数える。
結果は1行のJSON（`counts`と、必要な処理を保ったことの確認`checks`）で標準出力へ書く。
旧版にない入口は終了コード3（起動不能）で返し、検出の失敗と区別する。
"""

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
"""監査フックで数える、時間とホストの負荷に左右されない仕事量の項目。"""

_counts: list[dict[str, float]] = []
_inside = threading.local()


def _proc_kind(value: object) -> str | None:
    """`/proc`の読み取りを、自プロセスの情報（`self`）とホスト全体の走査（`host`）に分ける。

    自プロセスの`/proc/self/task`の読み取りはスレッドプールのスレッド数で揺れるため記録だけにし、
    `/proc`直下や他のプロセスを見る走査は判定に残す。
    """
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
    """列挙されたディレクトリの項目数。全件の走査を、列挙の回数ではなく見た件数で数える。"""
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
    """監査フックを呼んだ処理がimport機構か。呼出元のframeがない時（起動直後）は偽。  pyfltr: allow-comment"""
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
    """プロセスのCPU時間とファイルI/O（回数・バイト）。時間に左右されるCPUは参考値として返す。"""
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
    # 準備で溜まった世代別GCの回収が、割り当て量のわずかな差で区間へ入ると、入口のCPU時間に数えてしまう。  pyfltr: allow-comment
    gc.collect()
    # I/Oの読取自体を数えないよう、監査フックの集計の外で前後を読む。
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
    """無関係な会話のroot、登録簿、hook状態を`size`件ずつ置く（期限前なので回収されない）。"""
    for index in range(size):
        _write(state / "agents-server" / f"00000000-0000-4000-9000-{index:012d}" / "root.json")
        _write(state / "agents-server" / "sessions" / f"00000000-0000-4000-9000-{index:012d}.json")
        _write(state / "hook-sessions" / f"session-00000000-0000-4000-8000-{index:012d}.json")


def status_writer(workdir: pathlib.Path, size: int) -> dict[str, object]:
    """管理サービスの起動（状態ファイルの書込の有効化）。2回目の起動が共有状態の全件を見ないこと。"""
    from agent_toolkit._agents_server import shared_roots, status_file  # noqa: PLC0415

    state = workdir / "state"
    _shared_state(state, size)
    stale = state / "agents-server" / "stale-root" / "root.json"
    _write(stale, mtime=time.time() - 30 * 24 * 3600)

    def writer(root: str):
        return status_file.StatusFileWriter({}, shared_roots.StatusFileIdentity(root, "root.json", None), state_root=state)

    async def scenario() -> tuple[dict[str, int], bool]:
        first = writer("current-a")
        await first.activate_async()
        swept = not stale.exists()
        second = writer("current-b")
        with _counting() as counts:
            await second.activate_async()
        for item in (first, second):
            await item.deactivate_async()
        return counts, swept

    counts, swept = asyncio.run(scenario())
    return {"counts": counts, "checks": {"初回の起動が期限切れのrootを回収した": swept}}


def status_event(workdir: pathlib.Path, size: int) -> dict[str, object]:
    """管理サービスのイベント1件（稼働担当1件の状態変化の反映）。担当数に比例する投影の書込だけを許す。"""
    from agent_toolkit._agents_server import shared_roots, state, status_file  # noqa: PLC0415

    root = workdir / "state"
    sessions = {
        f"s-{index:04d}": state.SessionState(f"s-{index:04d}", str(workdir), announced=True) for index in range(max(size, 1))
    }
    for session in sessions.values():
        session.record_turn_started(f"turn-{session.session_id}")
    writer = status_file.StatusFileWriter(
        sessions, shared_roots.StatusFileIdentity("current", "root.json", None), state_root=root
    )

    async def scenario() -> tuple[dict[str, float], bool]:
        await writer.activate_async()
        target = sessions["s-0000"]
        before = writer.path.read_text(encoding="utf-8")
        with _counting() as counts:
            # 本番のturnの完了と同じく、投影に載るstatusと更新時刻も変える（turn_end自体は投影しない）。  pyfltr: allow-comment
            target.status = "completed"
            target.record_turn_completed()
            target.touch()
            await writer.flush_async()
        changed = writer.path.read_text(encoding="utf-8") != before
        await writer.deactivate_async()
        return counts, changed

    counts, changed = asyncio.run(scenario())
    return {"counts": counts, "checks": {"状態の変化を投影へ書いた": changed}}


def server_tick(workdir: pathlib.Path, size: int) -> dict[str, object]:
    """管理サービスの周期処理1巡（状態の投影の定期書込と負荷の区間計測）。担当数に比例する投影の書込だけを許す。"""
    from agent_toolkit._agents_server import shared_roots, state, status_file  # noqa: PLC0415

    try:
        from agent_toolkit._agents_server import service_load  # noqa: PLC0415

        recorder_class = vars(service_load)["Recorder"]
    except ImportError, KeyError:
        sys.exit(UNAVAILABLE)
    root = workdir / "state"
    sessions = {
        f"s-{index:04d}": state.SessionState(f"s-{index:04d}", str(workdir), announced=True) for index in range(max(size, 1))
    }
    for session in sessions.values():
        session.record_turn_started(f"turn-{session.session_id}")
    writer = status_file.StatusFileWriter(
        sessions, shared_roots.StatusFileIdentity("current", "root.json", None), state_root=root
    )
    recorder = recorder_class(workdir / "load", "generation", "100:123")
    (workdir / "load").mkdir()

    async def scenario() -> tuple[dict[str, float], bool]:
        await writer.activate_async()
        # 区間を閉じる巡回（最も仕事の多い巡回）を数えるため、それまでの巡回は数えずに進める。
        for tick in range(0, 300, 10):
            await recorder.sample(at=float(tick), wall_time=float(tick), active=size, events=0)
        with _counting() as counts:
            await writer.flush_heartbeat()
            await recorder.sample(at=300.0, wall_time=300.0, active=size, events=1)
        recorded = any((workdir / "load").iterdir())
        await writer.deactivate_async()
        return counts, recorded

    counts, recorded = asyncio.run(scenario())
    return {"counts": counts, "checks": {"負荷の区間を記録した": recorded}}


def session_end(workdir: pathlib.Path, size: int) -> dict[str, object]:
    """SessionEndのhook本体。間隔内の2回目が全件を見ないことと、clearで自会話の状態を消すこと。"""
    from agent_toolkit._common import session_state  # noqa: PLC0415
    from agent_toolkit._hooks import session_end_cleanup  # noqa: PLC0415

    own = "00000000-0000-4000-8000-ffffffffffff"
    own_path = session_state.state_path(own)
    # 版ごとの状態rootの決め方に従い、その版が掃引する場所へ置く。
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
    """stdio起動単位の寿命監視（撤去済みの旧入口）。同じ監視時間での子孫の列挙の回数を数える。"""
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
    """atkの共通起動。期限前の管理対象を、2回目以降の起動で検証し直さないこと。"""
    import datetime  # noqa: PLC0415

    from agent_toolkit import atk  # noqa: PLC0415
    from agent_toolkit._atk import managed_temp  # noqa: PLC0415

    # 試験の隔離が止めた自動掃引を、この入口の対象として有効に戻す。
    os.environ.pop("AGENT_TOOLKIT_DISABLE_AUTOMATIC_SWEEP", None)

    now = datetime.datetime.now(datetime.UTC)
    pending_ns = int((now - datetime.timedelta(days=6)).timestamp() * 1_000_000_000)
    expired_ns = int((now - datetime.timedelta(days=30)).timestamp() * 1_000_000_000)
    targets = [pathlib.Path(managed_temp.create_managed_temp(f"probe-{index:04d}")) for index in range(size)]
    expired = pathlib.Path(managed_temp.create_managed_temp("probe-expired"))
    for target, stamp in [*((target, pending_ns) for target in targets), (expired, expired_ns)]:
        for path in (target, *target.rglob("*")):
            # Windowsはリンク自身の時刻を変えられないため、リンクは据え置く。  pyfltr: allow-comment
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
    # 現行版は期限の到来した掃引を切り離した子で行うため、回収の完了を待つ。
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
    """`atk serve`が見るWI・計画・登録簿・各実行系の会話の記録を`size`件ずつ置く。  pyfltr: allow-comment

    WIのrepositoryと、置いたファイルを返す。
    再開記録は、値で読む版と本文を読む版のどちらでも同じ待ちになるよう、両方の形を固定の文字列で置く。
    """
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
        value = "" if index % 2 else "observation:\n  resume: observe\n  partials: '0'\n"
        record = "" if index % 2 else "## 反映後の観測の再開記録\n\n- 再開区分: 反映後の観測だけが残る\n"
        put(
            notes / "2026" / "10" / f"20261001-{index:06d}-001.md",
            f"---\ntarget_repo: github.com/example/repo\ntype: {kind}\nstate: inbox\n{value}---\n\n"
            f"## 質問\n\n{index}\n\n## 回答\n\n{record}",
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
    return notes, placed


def serve_idle(workdir: pathlib.Path, size: int) -> dict[str, object]:
    """常駐する`atk serve`。何も変わらない間は、画面を開いたままでも、保存済みの内容を読み直さないこと。

    実際に起動したアプリの定期処理（Git同期・索引の走査・Web Pushの走査）と、開いた画面が繰り返す取得を動かし、
    置いたファイルを開いた回数を数える。どの処理が読み直しても数えるため、入口ごとの試験を足さずに済む。
    ファイルを開かない計算と走査は、通知の走査が着手できるかを計算した回数、WIの本文の解析、計画の走査を別に数える。
    周期の数は時間で揺れるので、それに左右される項目（列挙や子の生成の総数）は数えない。  pyfltr: allow-comment
    """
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

    from agent_toolkit._atk.serve import app as serve_app  # noqa: PLC0415
    from agent_toolkit._atk.serve import config, entry_index, runtime, state, web_push  # noqa: PLC0415
    from agent_toolkit._atk.serve.plans import views  # noqa: PLC0415
    from agent_toolkit._atk.wi import observation_record, readiness, sync  # noqa: PLC0415
    from agent_toolkit._common import payg_budget  # noqa: PLC0415

    vars(payg_budget)["SPEND_CACHE_SECONDS"] = 0.0
    vars(runtime)["_BACKGROUND_SYNC_INTERVAL_SECONDS"] = 0.2
    vars(entry_index)["_RESCAN_SECONDS"] = 0.2
    vars(web_push)["_SCAN_INTERVAL_SECONDS"] = 0.2
    vars(sync)["PULL_MIN_INTERVAL_SECONDS"] = 0.0
    logging.disable(logging.CRITICAL)
    timing = workdir / "timing.jsonl"
    opened: list[str] = []

    def observe(event: str, args: tuple[object, ...]) -> None:
        if event == "open" and isinstance(args[0], (str, os.PathLike)) and os.path.realpath(args[0]) in placed:
            opened.append(os.fspath(args[0]))

    sys.addaudithook(observe)
    calls = {"readiness": 0, "markdown": 0, "plan_scan": 0}

    def count(owner: object, name: str, key: str, counted: Callable[..., bool] = lambda *_args, **_kwargs: True) -> None:
        original = getattr(owner, name)

        def counting(*args: object, **kwargs: object) -> object:
            calls[key] += counted(*args, **kwargs)
            return original(*args, **kwargs)

        setattr(owner, name, counting)

    count(readiness, "calculate_readiness", "readiness")
    # 存在しない保存先は監視できず毎回見る（見るだけで終わる）ため、置いた計画の保存先だけを数える。  pyfltr: allow-comment
    count(views, "scan_files", "plan_scan", lambda root, *_args, **_kwargs: root.is_dir())
    count(vars(observation_record)["_MARKDOWN"], "parse", "markdown")

    def recorded(text: str) -> int:
        return timing.read_text(encoding="utf-8").count(text) if timing.exists() else 0

    async def until(text: str, count: int) -> None:
        async with asyncio.timeout(60):
            while recorded(text) < count:
                await asyncio.sleep(0.02)

    screens = (
        "/api/settings",
        "/api/usage",
        "/api/usage/payg-budget",
        "/api/agents/list",
        "/api/process-loop/status",
        "/api/entries",
        "/api/sessions/list",
        "/api/plans/files",
    )

    async def scenario() -> tuple[dict[str, float], dict[str, int], int, int]:
        current = state.ServeState(notes)
        app = serve_app.create_app(notes, config.ServeConfig("127.0.0.1", 28766), current, timing_log_path=timing)
        async with current:
            await app.startup()
            try:
                client = app.test_client()
                statuses = {path: (await client.get(path)).status_code for path in screens}
                # 初回の集計中だけ返す503を待ち、測定中の応答は再試行せずに判定する。  pyfltr: allow-comment
                loop_status = "/api/process-loop/status"
                async with asyncio.timeout(30):
                    while statuses[loop_status] == 503:
                        await asyncio.sleep(0.1)
                        statuses[loop_status] = (await client.get(loop_status)).status_code
                await until("index-text-preload", 1)
                await until('"pulled"', 1)
                before, started, cpu = recorded('"pulled"'), len(opened), time.process_time()
                calls.update(markdown=0, plan_scan=0)
                for _ in range(2):
                    for path in screens:
                        statuses[path] = max(statuses[path], (await client.get(path)).status_code)
                calls["readiness"] = 0
                statuses["/api/uwi-notices"] = (await client.get("/api/uwi-notices")).status_code
                await until('"pulled"', recorded('"pulled"') + 3)
                counts = {"open": float(len(opened) - started), "cpu_seconds": time.process_time() - cpu, **calls}
                return counts, statuses, recorded('"pulled"') - before, started
            finally:
                current.request_shutdown()
                await app.shutdown()

    counts, statuses, cycles, started = asyncio.run(scenario())
    return {
        "counts": counts,
        "checks": {
            "起動の時は置いたファイルを読んだ": started >= size,
            "定期のGit同期が取り込みを3回終えた": cycles >= 3,
            **{f"{path}が応答した（{status}）": status == 200 for path, status in statuses.items()},
        },
    }


SCENARIOS = {
    "serve_idle": serve_idle,
    "status_writer": status_writer,
    "status_event": status_event,
    "server_tick": server_tick,
    "session_end": session_end,
    "lifetime": lifetime,
    "managed_temp_startup": managed_temp_startup,
}


def prepare_fake_environment(runtime: pathlib.Path, python: pathlib.Path) -> None:
    """ランチャーが探す準備済みの共有依存環境を、試験を動かしている仮想環境へのリンクで作る。  pyfltr: allow-comment

    依存の同期（ネットワークと時間を要する）を省き、旧版と現行版のランチャーを同じPythonで比べるための準備である。
    指定したソースの`plugin_environment`が選ぶ場所に、`pyvenv.cfg`のコピーと実行ファイル・site-packagesへのリンクを置く。
    """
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
