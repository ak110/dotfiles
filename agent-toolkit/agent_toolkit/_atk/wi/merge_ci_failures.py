from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable, Sequence

from agent_toolkit._atk import commit_ci, wait_ci_forge
from agent_toolkit._atk.wait_ci_records import JobRecord, RunListError, RunRecord
from agent_toolkit._common import network_retry, process_tree

_MAX_JOBS = 3
_MAX_NAMES = 10
_PYTEST_FAILED = re.compile(r"(?:^|\s)(?:FAILED|ERROR) (\S+::\S+)")
_PYFLTR_FAILED = re.compile(r'"command":"([^"]+)"[^\n]*?"status":"failed"')
_FAILED = frozenset({commit_ci.State.FAILURE, commit_ci.State.HELD, commit_ci.State.CANCELLED})


def failed_names(log: str) -> list[str]:
    names: dict[str, None] = {}
    for line in log.splitlines():
        for pattern in (_PYTEST_FAILED, _PYFLTR_FAILED):
            for match in pattern.finditer(line):
                names[match.group(1)] = None
    return list(names)


def _github_log(location: str, job: JobRecord, timeout: float) -> str:
    target = wait_ci_forge.parse_repository(location)
    repo = target.project_path if target.hostname in (None, "github.com") else f"{target.hostname}/{target.project_path}"
    result = network_retry.retry_result(
        lambda remaining: process_tree.run_with_timeout(
            ["gh", "run", "view", "--repo", repo, "--job", str(job["databaseId"]), "--log-failed"],
            capture_output=True,
            timeout=remaining,
            check=False,
        ),
        deadline=time.monotonic() + timeout,
    )
    return result.stdout.decode("utf-8", errors="replace")


def describe(
    forge: str,
    location: str,
    runs: Sequence[RunRecord],
    jobs_of: Callable[[str, RunRecord, float], Sequence[JobRecord]],
    timeout: float,
) -> str:
    failed_jobs: list[JobRecord] = []
    for run in runs:
        if commit_ci.run_state(run) not in _FAILED:
            continue
        try:
            failed_jobs.extend(
                job
                for job in jobs_of(location, run, timeout)
                if not job.get("allowFailure") and commit_ci.conclusion_state(job.get("conclusion")) in _FAILED
            )
        except RunListError, OSError, subprocess.SubprocessError:
            continue
    if not failed_jobs:
        return ""
    text = f"。失敗したジョブ: {', '.join(str(job['name']) for job in failed_jobs[:_MAX_NAMES])}"
    tests: list[str] = []
    if forge == "github":
        for job in failed_jobs[:_MAX_JOBS]:
            try:
                tests.extend(name for name in failed_names(_github_log(location, job, timeout)) if name not in tests)
            except OSError, subprocess.SubprocessError, KeyError, process_tree.ReclaimError:
                continue
    if tests:
        omitted = len(tests) - _MAX_NAMES
        text += f"。失敗した試験・コマンド: {', '.join(tests[:_MAX_NAMES])}" + (f" ほか{omitted}件" if omitted > 0 else "")
    return text
