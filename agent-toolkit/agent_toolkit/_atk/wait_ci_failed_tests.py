"""GitHubの失敗jobのログを取得して保存し、pytestの失敗した試験名を抜き出す。  pyfltr: allow-comment

失敗の早期報告（終了コード6）と全体終了（終了コード1）の出力に添える診断であり、終了コードと次の操作を変えない。
ログの取得はjob単位のAPI（`gh api repos/<owner>/<repo>/actions/jobs/<job ID>/logs`）で行う。
`gh run view --log-failed`と`--job <ID> --log`はrun全体の終了までログを返さないため使わない。

取得は1つのjobの期限と1回の出力の合計の期限を持ち、失敗jobが複数あっても並行して取得し合計を超えて待たない。
期限の値は手元の実測（約4MBのpytestのjobログで6〜17秒、小さいjobログで約1.5秒）に余裕を持たせて決めた。
保存済みのjobのログは取り直さない。
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import dataclasses
import os
import pathlib
import re
import subprocess
import time
from collections.abc import Callable, Generator, Sequence
from typing import Any

from agent_toolkit._common import process_tree as _process_tree
from agent_toolkit._git import forge_cli as _forge_cli

JOB_LOG_TIMEOUT = 30.0
TOTAL_LOG_TIMEOUT = 60.0

LogFetchFn = Callable[[Sequence[str], float], bytes]

# パラメーターIDは「 - 」を含みうるため、角括弧の中は区切りか行末の直前の「]」までとする。 pyfltr: allow-comment
_SUMMARY_LINE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}T\S+Z )?(?:FAILED|ERROR) "
    r"(?P<node>\S+?\.py(?:::[^\s\[]+)*(?:\[.*?\](?= - |\s*$))?)(?: - .*)?\s*$"
)


@dataclasses.dataclass
class _Diagnostics:
    repository: str
    log_dir: Callable[[], pathlib.Path]
    fetch: LogFetchFn
    job_timeout: float
    total_timeout: float


_ACTIVE: contextvars.ContextVar[_Diagnostics | None] = contextvars.ContextVar("wait_ci_failed_tests", default=None)


def fetch_with_gh(command: Sequence[str], timeout: float) -> bytes:
    result = _process_tree.run_with_timeout(list(command), capture_output=True, timeout=timeout)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise OSError(f"終了コード{result.returncode}: {detail[-1] if detail else ''}")
    return result.stdout


@contextlib.contextmanager
def enabled(
    repository: str,
    log_dir: Callable[[], pathlib.Path],
    fetch: LogFetchFn | None = None,
    *,
    job_timeout: float = JOB_LOG_TIMEOUT,
    total_timeout: float = TOTAL_LOG_TIMEOUT,
) -> Generator[None]:
    diagnostics = _Diagnostics(repository, log_dir, fetch or fetch_with_gh, job_timeout, total_timeout)
    token = _ACTIVE.set(diagnostics)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def extract_failed_tests(text: str) -> list[str]:
    nodes: list[str] = []
    for line in text.splitlines():
        if (match := _SUMMARY_LINE.match(line.rstrip("\r"))) and match["node"] not in nodes:
            nodes.append(match["node"])
    return nodes


def _fetch_one(diagnostics: _Diagnostics, job_id: int, path: pathlib.Path, timeout: float) -> bytes:
    if path.is_file():
        return path.read_bytes()
    command = _forge_cli.failure_log_commands("github", diagnostics.repository, str(job_id), job=True)[0]
    body = diagnostics.fetch(command, timeout)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
    partial.write_bytes(body)
    partial.replace(path)
    return body


def _describe(future: concurrent.futures.Future[bytes] | None, path: pathlib.Path, job_timeout: float) -> list[str]:
    if future is None or not future.done():
        return ["  失敗した試験: 未取得（試験名を抜き出せなかった: ログ取得が合計の期限内に終わらなかった）"]
    error = future.exception()
    if isinstance(error, subprocess.TimeoutExpired):
        return [f"  失敗した試験: 未取得（試験名を抜き出せなかった: ログ取得が期限{job_timeout:.0f}秒内に終わらなかった）"]
    if error is not None:
        return [f"  失敗した試験: 未取得（試験名を抜き出せなかった: ログ取得に失敗した: {error}）"]
    nodes = extract_failed_tests(future.result().decode("utf-8", errors="replace"))
    lines = [f"  失敗した試験: {node}" for node in nodes] or [
        "  失敗した試験: 試験名を抜き出せなかった: ログにpytestの失敗の行（FAILED・ERROR）が無い"
    ]
    return [*lines, f"  ログ: {path}"]


def describe_failures(failures: Sequence[tuple[dict[str, Any], str]], forge: str) -> dict[int, list[str]]:
    diagnostics = _ACTIVE.get()
    if diagnostics is None or forge != "github":
        return {}
    job_ids = [
        record["databaseId"]
        for record, kind in failures
        if kind == "job" and isinstance(record.get("databaseId"), int) and not isinstance(record.get("databaseId"), bool)
    ]
    if not job_ids:
        return {}
    try:
        log_dir = diagnostics.log_dir()
    except OSError as error:
        reason = f"  失敗した試験: 未取得（試験名を抜き出せなかった: ログの保存先を準備できない: {error}）"
        return {job_id: [reason] for job_id in job_ids}
    paths = {job_id: log_dir / f"job-{job_id}.log" for job_id in job_ids}
    deadline = time.monotonic() + diagnostics.total_timeout
    timeout = min(diagnostics.job_timeout, diagnostics.total_timeout)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(job_ids), thread_name_prefix="wait-ci-log")
    try:
        futures = {job_id: executor.submit(_fetch_one, diagnostics, job_id, paths[job_id], timeout) for job_id in job_ids}
        concurrent.futures.wait(futures.values(), timeout=max(0.0, deadline - time.monotonic()))
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return {job_id: _describe(futures.get(job_id), paths[job_id], diagnostics.job_timeout) for job_id in job_ids}
