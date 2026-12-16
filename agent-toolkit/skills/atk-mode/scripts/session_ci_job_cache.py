"""初回の失敗ジョブのうち、定型の試験結果だけを再利用する。"""

import hashlib
import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_toolkit._common import state_paths

_VERSION = 1
_MAX_BYTES = 1024 * 1024
_JOB = re.compile(
    r"pytest-root|browser-e2e|test-windows(?: \(tests\))?|pytest(?:-toolkit)? \(\d\.\d{1,2}(?:, \d{1,2}/\d{1,2})?\)"
)
_STEP = re.compile(r"pytest|Python \d\.\d{1,2} pytest (?:直下|toolkit)|ビルドと試験")
_NODE = re.compile(r"(?:[\w-]+/)*\w+\.py(?:::Test\w+)*::test_\w+", re.ASCII)
_DATE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def _identifier(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 512 and pattern.fullmatch(value) is not None


def _safe_job(job: Any) -> bool:
    if not isinstance(job, dict) or job.keys() != {
        "job",
        "job_id",
        "steps",
        "conclusion",
        "started_at",
        "completed_at",
        "junit",
    }:
        return False
    junit = job["junit"]
    return (
        _matches(_JOB, job["job"])
        and _identifier(job["job_id"])
        and isinstance(job["steps"], list)
        and all(_matches(_STEP, step) for step in job["steps"])
        and job["conclusion"] in ("failure", "timed_out")
        and all(_matches(_DATE, job[key]) for key in ("started_at", "completed_at"))
        and isinstance(junit, dict)
        and junit.keys() == {"artifact_id", "node_ids", "unresolved_node_count"}
        and _identifier(junit["artifact_id"])
        and isinstance(junit["node_ids"], list)
        and bool(junit["node_ids"])
        and all(_matches(_NODE, node) for node in junit["node_ids"])
        and junit["unresolved_node_count"] == 0
    )


def _complete(result: Any) -> bool:
    return (
        isinstance(result, dict)
        and result.keys() == {"jobs", "aggregation_jobs"}
        and isinstance(result["jobs"], list)
        and bool(result["jobs"])
        and all(_safe_job(job) for job in result["jobs"])
        and isinstance(result["aggregation_jobs"], list)
        and all(_matches(_JOB, name) for name in result["aggregation_jobs"])
    )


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
                if isinstance(row, dict) and row.get("version") == _VERSION and row.get("key") == path.stem:
                    result = row.get("result")
                    if isinstance(result, dict) and _complete(result):
                        self.hit = True
                        return result
        except OSError, ValueError, RecursionError:
            return None
        return None

    def save(self, url: str, commit: str, result: dict[str, Any]) -> None:
        if not _complete(result):
            return
        try:
            path = self._path(url, commit)
            data = json.dumps({"version": _VERSION, "key": path.stem, "result": result}).encode()
            if len(data) > _MAX_BYTES:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as stream:
                stream.write(data)
                stream.close()
                Path(stream.name).replace(path)
        except OSError, ValueError:
            return
