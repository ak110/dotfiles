import hashlib
import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_toolkit._common import state_paths

# 保存の形式か保存する内容を決める処理を変える時に上げ、前の版の保存を使わずに取り直す。  # pyfltr: allow-comment
# session_ci_failure_evidenceの`_artifact_prefix`の対応を変える時も上げる。  # pyfltr: allow-comment
_VERSION = 4
_MAX_BYTES = 1024 * 1024
_NAME = re.compile(r"[^\x00-\x1f\x7f-\x9f\u2028\u2029]{1,512}")


def _identifier(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _junit(junit: Any) -> bool:
    if not isinstance(junit, dict) or not isinstance(junit.get("missing", ""), str):
        return False
    if not (found := junit.keys() - {"missing"}):
        return "missing" in junit
    return (
        found == {"artifact_id", "node_ids", "unresolved_node_count"}
        and _identifier(junit["artifact_id"])
        and _strings(junit["node_ids"])
        and isinstance(junit["unresolved_node_count"], int)
        and not isinstance(junit["unresolved_node_count"], bool)
        and junit["unresolved_node_count"] >= 0
    )


def _job(job: Any) -> bool:
    return (
        isinstance(job, dict)
        and job.keys() - {"junit"} == {"job", "job_id", "steps", "conclusion", "started_at", "completed_at"}
        and isinstance(job["job"], str)
        and _identifier(job["job_id"])
        and _strings(job["steps"])
        and isinstance(job["conclusion"], str)
        and all(job[key] is None or isinstance(job[key], str) for key in ("started_at", "completed_at"))
        and ("junit" not in job or _junit(job["junit"]))
    )


def _valid(result: Any) -> bool:
    return (
        isinstance(result, dict)
        and result.keys() == {"jobs", "aggregation_jobs"}
        and isinstance(result["jobs"], list)
        and all(_job(job) for job in result["jobs"])
        and _strings(result["aggregation_jobs"])
    )


def _bounded_names(result: dict[str, Any]) -> bool:
    for job in result["jobs"]:
        if not _NAME.fullmatch(job["job"]) or not all(map(_NAME.fullmatch, job["steps"])):
            return False
    return all(map(_NAME.fullmatch, result["aggregation_jobs"]))


@dataclass
class JobCache:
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
                    and _valid(row.get("result"))
                ):
                    self.hit = True
                    return row["result"]
        except OSError, ValueError, RecursionError:
            return None
        return None

    def save(self, url: str, commit: str, result: dict[str, Any]) -> None:
        if not _valid(result) or not _bounded_names(result):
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
