"""初回の失敗ジョブのうち、定型の試験結果だけを再利用する。"""

import hashlib
import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_toolkit._common import state_paths
from session_ci_node_source import verified_node

_VERSION = 2
_MAX_BYTES = 1024 * 1024
_JOB = re.compile(
    r"python-lint(?:-other)? \(\d\.\d{1,2}\)|pytest-root|browser-e2e|"
    r"test-windows(?: \(tests\))?|pytest(?:-toolkit)? \(\d\.\d{1,2}(?:, \d{1,2}/\d{1,2})?\)"
)
_STEP = re.compile(r"pytest|Python \d\.\d{1,2} pytest(?: 直下| toolkit|以外の検査)|ビルドと試験")
_NODE = re.compile(r"(?:[\w-]+/)*\w+\.py::(?:test_\w+|[\da-f]{64})", re.ASCII)
_DATE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def _identifier(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 512 and pattern.fullmatch(value) is not None


def _safe_job(job: Any) -> bool:
    if not isinstance(job, dict) or job.keys() - {"junit"} != {
        "job",
        "job_id",
        "steps",
        "conclusion",
        "started_at",
        "completed_at",
    }:
        return False
    if not (
        _matches(_JOB, job["job"])
        and _identifier(job["job_id"])
        and isinstance(job["steps"], list)
        and all(_matches(_STEP, step) for step in job["steps"])
        and job["conclusion"] in ("failure", "timed_out")
        and all(_matches(_DATE, job[key]) for key in ("started_at", "completed_at"))
    ):
        return False
    if job["job"].startswith("python-lint-other "):
        return "junit" not in job
    junit = job.get("junit")
    return (
        isinstance(junit, dict)
        and junit.keys() == {"artifact_id", "node_ids", "unresolved_node_count"}
        and _identifier(junit["artifact_id"])
        and isinstance(junit["node_ids"], list)
        and bool(junit["node_ids"])
        and all(_matches(_NODE, node) for node in junit["node_ids"])
        and junit["unresolved_node_count"] == 0
    )


def _verified(result: Any, commit: str, *, reading: bool) -> dict[str, Any] | None:
    if not (
        isinstance(result, dict)
        and result.keys() == {"jobs", "aggregation_jobs"}
        and isinstance(result["jobs"], list)
        and bool(result["jobs"])
        and all(_safe_job(job) for job in result["jobs"])
        and isinstance(result["aggregation_jobs"], list)
        and all(_matches(_JOB, name) for name in result["aggregation_jobs"])
    ):
        return None
    jobs = []
    for job in result["jobs"]:
        if "junit" not in job:
            jobs.append(job)
            continue
        nodes = [verified_node(commit, node, reading=reading) for node in job["junit"]["node_ids"]]
        if None in nodes:
            return None
        jobs.append({**job, "junit": {**job["junit"], "node_ids": nodes}})
    return {"jobs": jobs, "aggregation_jobs": result["aggregation_jobs"]}


@dataclass
class JobCache:
    """1回の収集専用。並列の収集同士は状態を共有しない。"""

    attempts: int
    hit: bool = False

    def _path(self, url: str, commit: str) -> Path:
        key = hashlib.sha256(f"{url}:1:{self.attempts}:{commit}".encode()).hexdigest()
        return state_paths.state_dir() / "ci-first-failures" / f"{key}.json"

    def read(self, url: str, commit: str) -> dict[str, Any] | None:
        try:
            path = self._path(url, commit)
            with path.open("rb") as stream:
                data = stream.read(_MAX_BYTES + 1)
            if len(data) <= _MAX_BYTES:
                row = json.loads(data)
                if (
                    isinstance(row, dict)
                    and type(row.get("version")) is int
                    and row.get("version") == _VERSION
                    and row.get("key") == path.stem
                ):
                    result = _verified(row.get("result"), commit, reading=True)
                    if result is not None:
                        self.hit = True
                        return result
        except OSError, ValueError, RecursionError:
            return None
        return None

    def save(self, url: str, commit: str, result: dict[str, Any]) -> None:
        checked = _verified(result, commit, reading=False)
        if checked is None:
            return
        try:
            path = self._path(url, commit)
            data = json.dumps({"version": _VERSION, "key": path.stem, "result": checked}).encode()
            if len(data) > _MAX_BYTES:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as stream:
                stream.write(data)
                stream.close()
                Path(stream.name).replace(path)
        except OSError, ValueError:
            return
