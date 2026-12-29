from __future__ import annotations

import collections
import contextlib
import functools
import json
import logging
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import typing

from agent_toolkit._atk import public_model_prices
from agent_toolkit._common import file_times, launch_tree, module_launch, windows_job
from agent_toolkit._common import process_tree as _process_tree
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.model_pricing import PRICE_TABLE_ID

logger = logging.getLogger(__name__)


_MAX_FAMILIES = 4000

_FLUSH_INTERVAL_SEC = 30.0

_CACHE_VERSION = 4
"""同じ記録から出る費用が変わる時に上げ、前のバージョンの結果を算出し直す。 pyfltr: allow-comment(判断の理由)"""

_Stamp = tuple[str, int, int] | tuple[str, None, None]


def _stamp(path: pathlib.Path | str) -> _Stamp:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return str(path), None, None
    return str(path), st.st_mtime_ns, st.st_size


def family_stamps(members: typing.Iterable[pathlib.Path]) -> list[_Stamp]:
    stamps: list[_Stamp] = []
    for member in members:
        stamps.append(_stamp(member))
        stamps.append(_stamp(member.with_suffix("") / "subagents"))
    return stamps


def _listed(values: typing.Sequence[str] | None) -> list[str] | None:
    return None if values is None else list(values)


class FamilyCostCache:
    def __init__(self, path: pathlib.Path | None, *, state_root: pathlib.Path | None = None) -> None:
        self._path = path
        self._state_root = state_root
        self._lock = threading.Lock()
        self._families: collections.OrderedDict[str, dict[str, typing.Any]] = collections.OrderedDict()
        self._dirty = False
        self._prices = public_model_prices.PublicPrices(None if path is None else path.with_name(public_model_prices.FILENAME))
        if path is not None:
            self._load(path)

    def _load(self, path: pathlib.Path) -> None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except ValueError as error:
            logger.info("推定費用の保存結果が壊れているため、算出し直して次の保存で置き換えます: %s: %s", path, error)
            return
        except OSError as error:
            logger.warning(
                "推定費用の保存結果を読めないため、serveの再起動後は家族の推定費用を算出し直します: %s: %s。"
                "保存先の読取・書込権限を確認してください",
                path,
                error,
            )
            return
        if (
            not isinstance(payload, dict)
            or payload.get("version") != _CACHE_VERSION
            or payload.get("price_table") != PRICE_TABLE_ID
        ):
            return
        families = payload.get("families")
        if isinstance(families, dict):
            for key, value in families.items():
                if isinstance(value, dict) and isinstance(value.get("stamps"), list) and isinstance(value.get("cost"), dict):
                    self._families[key] = value

    def launches(self) -> launch_tree.LaunchTree | None:
        return launch_tree.current(self._state_root)

    def get(
        self, root: pathlib.Path, *, launches: typing.Callable[[], launch_tree.LaunchTree | None] | None = None
    ) -> dict[str, typing.Any] | None:
        """`launches`は、多くの家族を続けて確かめる側が、起動の関係の照合をまとめるために渡す。
        pyfltr: allow-comment(判断の理由)
        """
        key = str(root)
        with self._lock:
            entry = self._families.get(key)
        if entry is None or entry.get("prices", "") != self._prices.current().identity:
            return None
        if any(_stamp(path) != (path, mtime, size) for path, mtime, size in entry["stamps"]):
            return None
        # 起動した担当は、家族の記録が変わらないまま増えることも、別の会話へ移ることもある。
        # pyfltr: allow-comment(判断の理由)
        if (conversations := entry["conversations"]) and entry["launched"] != _listed(
            launch_tree.launched_conversations((launches or self.launches)(), conversations)
        ):
            return None
        self.request_prices(entry["cost"])
        return entry["cost"]

    def public_prices(self) -> public_model_prices.Prices:
        return self._prices.current()

    def request_prices(self, cost: dict[str, typing.Any]) -> None:
        self._prices.request(cost.get("unknown_models") or ())

    def put(
        self,
        root: pathlib.Path,
        members: typing.Sequence[pathlib.Path],
        cost: dict[str, typing.Any],
        started_ns: int,
        *,
        prices: str = "",
        conversations: typing.Sequence[str] = (),
        launched: typing.Sequence[str] | None = None,
        save: bool = True,
    ) -> None:
        stamps = family_stamps(members)
        if not file_times.settled(*(mtime for _, mtime, _ in stamps if mtime is not None), read_started_ns=started_ns):
            return
        with self._lock:
            self._families[str(root)] = {
                "stamps": [list(stamp) for stamp in stamps],
                "cost": cost,
                "prices": prices,
                "conversations": list(conversations),
                "launched": _listed(launched),
            }
            self._families.move_to_end(str(root))
            while len(self._families) > _MAX_FAMILIES:
                self._families.popitem(last=False)
            self._dirty = True
        if save:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            if not self._dirty:
                return
            self._dirty = False
            content = json.dumps(
                {"version": _CACHE_VERSION, "price_table": PRICE_TABLE_ID, "families": self._families}, ensure_ascii=False
            )
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(self._path, content)
        except OSError as error:
            logger.warning(
                "推定費用の算出結果を保存できないため、serveの再起動後は家族の推定費用を算出し直します: %s: %s。"
                "保存先ディレクトリの書込権限と空き容量を確認してください",
                self._path,
                error,
            )


def now_ns() -> int:
    return time.time_ns()


class FamilyCostWarmer:
    def __init__(
        self,
        cache: FamilyCostCache,
        *,
        claude_home: pathlib.Path,
        codex_home: pathlib.Path,
        state_dir: pathlib.Path | None,
        slim_directory: pathlib.Path | None,
    ) -> None:
        self._cache = cache
        self._homes = {
            "claude_home": str(claude_home),
            "codex_home": str(codex_home),
            "state_dir": str(state_dir) if state_dir else None,
            "slim_directory": str(slim_directory) if slim_directory else None,
        }
        self._condition = threading.Condition()
        self._pending: list[tuple[str, str]] = []
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen[str] | None = None
        self._worker_cleanup: contextlib.ExitStack | None = None
        self._worker_failure: _process_tree.ReclaimError | None = None

    def request(self, targets: typing.Sequence[tuple[str, str]]) -> None:
        with self._condition:
            if self._stopping:
                return
            self._pending = list(targets)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="atk-serve-cost-warmer", daemon=True)
                self._thread.start()
            self._condition.notify()

    def stop(self) -> None:
        with self._condition:
            self._stopping = True
            self._pending = []
            cleanup, thread = self._worker_cleanup, self._thread
            self._worker_cleanup = None
            self._process = None
            self._condition.notify()
        if cleanup is not None:
            failure = _stop_worker(cleanup)
            if failure is not None:
                with self._condition:
                    self._worker_failure = failure
        elif self._worker_failure is not None and not self._worker_failure.retry():
            self._worker_failure = None
        if thread is not None:
            thread.join()
        self._cache.flush()
        if self._worker_failure is not None:
            raise self._worker_failure

    def _run(self) -> None:
        deadline = None
        launches = functools.cache(self._cache.launches)
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                self._cache.flush()
                deadline = None
            with self._condition:
                if self._stopping:
                    return
                if not self._pending:
                    launches.cache_clear()
                    self._condition.wait(None if deadline is None else deadline - time.monotonic())
                    continue
                engine, raw_path = self._pending.pop(0)
            try:
                if self._cache.get(pathlib.Path(raw_path), launches=launches) is not None:
                    continue
                # 算出の間に起動の関係が変わり得るため、次の家族から読み直す。 pyfltr: allow-comment(判断の理由)
                launches.cache_clear()
                result = self._compute(engine, raw_path)
                if result is None:
                    continue
                self._cache.request_prices(result["cost"])
                if result.get("reusable"):
                    self._cache.put(
                        pathlib.Path(raw_path),
                        [pathlib.Path(member) for member in result["members"]],
                        result["cost"],
                        result["started_ns"],
                        prices=result["prices"],
                        conversations=result["conversations"],
                        launched=result["launched"],
                        save=False,
                    )
                    if deadline is None:
                        deadline = time.monotonic() + _FLUSH_INTERVAL_SEC
            except OSError as error:
                logger.warning(
                    "この記録の推定費用の背景計算を見送り、次の記録に進みます: %s: %s。記録の読取権限を確認してください",
                    raw_path,
                    error,
                )

    def _compute(self, engine: str, raw_path: str) -> dict[str, typing.Any] | None:
        with self._condition:
            if self._stopping:
                return None
            if self._worker_failure is not None:
                if self._worker_failure.retry():
                    self._pending = []
                    logger.warning(
                        "背景計算ワーカーの回収が未確認のため再生成しません: %s。"
                        "一覧のPIDと起動コマンドで対象を確かめ、不要なら終了させてください",
                        self._worker_failure.residual,
                    )
                    return None
                self._worker_failure = None
            if self._process is None:
                try:
                    with contextlib.ExitStack() as cleanup:
                        self._process = cleanup.enter_context(_start_worker())
                        self._worker_cleanup = cleanup.pop_all()
                except OSError as error:
                    self._pending = []
                    logger.warning(
                        "推定費用を背景で算出する別プロセスを起動できないため、背景の算出を止めます: %s。"
                        "画面で開いた記録の推定費用はリクエストの中で算出し、次にセッション一覧を走査し直した時に起動し直します。"
                        "繰り返す場合は、%s",
                        error,
                        _WORKER_START_CHECK,
                    )
                    return None
            process = self._process
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(json.dumps({"engine": engine, "path": raw_path, **self._homes}) + "\n")
            process.stdin.flush()
            line = process.stdout.readline()
            result = json.loads(line) if line.endswith("\n") else None
        except OSError, ValueError:
            result = None
        if isinstance(result, dict) and result.get("path") == raw_path:
            if "error" in result:
                logger.debug("推定費用を背景で算出できません: %s: %s", raw_path, result["error"])
                return None
            return result
        with self._condition:
            stopping = self._stopping
            cleanup = self._worker_cleanup
            self._worker_cleanup = None
            self._process = None
            self._pending = []
        if cleanup is not None:
            failure = _stop_worker(cleanup)
            if failure is not None:
                with self._condition:
                    self._worker_failure = failure
        if not stopping and process.returncode != -signal.SIGTERM:
            logger.warning(
                "推定費用を背景で算出する別プロセスが終了コード%sで終了したため、背景の算出を止めます。"
                "画面で開いた記録の推定費用はリクエストの中で算出し、次にセッション一覧を走査し直した時に背景の算出を再開します。"
                "繰り返す場合は、serveのログでこの警告の前に出た別プロセスの例外を確認してください",
                process.returncode,
            )
        return None


_WORKER_START_CHECK = (
    "タスクマネージャーの「詳細」タブでserveのユーザーのプロセス数・ハンドル数と空きメモリーを確認してください"
    if sys.platform == "win32"
    else "プロセス数とファイル記述子の上限（`ulimit -u`・`ulimit -n`）と現在の使用数を確認してください"
)


@contextlib.contextmanager
def _start_worker() -> typing.Generator[subprocess.Popen[str]]:
    process = None
    try:
        with _process_tree.process_scope(
            module_launch.command(pathlib.Path(__file__).resolve().parents[3], "agent_toolkit._atk.serve.session_cost_worker"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            close_streams=False,
        ) as process:
            yield process
    finally:
        if process is not None:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    with contextlib.suppress(BrokenPipeError):
                        stream.close()


def _stop_worker(cleanup: contextlib.ExitStack) -> _process_tree.ReclaimError | None:
    try:
        cleanup.close()
    except _process_tree.ReclaimError as error:
        logger.warning(
            "推定費用を背景で算出する別プロセスを回収できませんでした: %s。"
            "一覧のPIDと起動コマンドで対象を確かめ、不要なら終了させてください",
            error.residual,
        )
        return error
    return None
