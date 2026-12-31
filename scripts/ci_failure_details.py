"""全ジョブログは約4.7MBで取得に約68秒かかり、ジョブの注記は約0.4秒で読める（2027年1月1日の実測）。
注記に落ちた試験や検査の名前があるため、ログは注記に中身がないジョブだけ取得する。 pyfltr: allow-comment(判断の理由)
"""

import collections.abc
import concurrent.futures
import json
import pathlib
import shlex
import subprocess
import typing

import ci_annotations
from agent_toolkit._atk import wait_ci_failed_tests
from agent_toolkit._git import forge_cli

_ANNOTATION_TIMEOUT = 20.0
_WITHOUT_CONTENT = (
    "Process completed with exit code",
    "The operation was canceled",
    ci_annotations.UNREADABLE_RESULT,
    ci_annotations.NO_FAILURE_RECORD,
)
_MESSAGE_LINES = 2

type Job = dict[str, typing.Any]


def log_command(repository: str, job_id: int) -> str:
    return shlex.join(forge_cli.failure_log_commands("github", repository, str(job_id), job=True)[0])


def _describe_annotation(annotation: Job) -> str:
    lines = [line.strip() for line in str(annotation.get("message") or "").splitlines() if line.strip()]
    title, path = str(annotation.get("title") or ""), str(annotation.get("path") or "")
    # 位置のない注記には、GitHubが`.github`を補う。 pyfltr: allow-comment(外部制約)
    location = f"{path}:{annotation.get('start_line')}" if path not in {"", ".github"} else ""
    heading = "" if lines and lines[0] in title else title
    return ": ".join(part for part in (location, heading, *lines[:_MESSAGE_LINES]) if part)


def _annotation_lines(repository: str, job_id: int) -> list[str]:
    command = ["gh", "api", f"repos/{repository}/check-runs/{job_id}/annotations?per_page=100"]
    try:
        annotations = json.loads(wait_ci_failed_tests.fetch_with_gh(command, _ANNOTATION_TIMEOUT))
    except OSError, ValueError, subprocess.SubprocessError:
        return []
    if not isinstance(annotations, list):
        return []
    failures = [
        annotation
        for annotation in annotations
        if isinstance(annotation, dict)
        and annotation.get("annotation_level") == "failure"
        and str(annotation.get("message") or "").strip()
        and not str(annotation["message"]).startswith(_WITHOUT_CONTENT)
    ]
    if not failures:
        return []
    lines = [f"  失敗の注記: {_describe_annotation(annotation)}" for annotation in failures]
    if len(failures) >= ci_annotations.MAX_ANNOTATIONS:
        lines.append(f"  注記は{ci_annotations.MAX_ANNOTATIONS}件までのため、ほかにも失敗がありうる。全件はログで確かめる。")
    return [*lines, f"  ログの取得: `{log_command(repository, job_id)}`"]


def show_and_list_described(repository: str, logs_dir: pathlib.Path, jobs: collections.abc.Sequence[Job]) -> set[int]:
    if not jobs:
        return set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as executor:
        fetched = executor.map(lambda job: _annotation_lines(repository, job["databaseId"]), jobs)
        annotated = {job["databaseId"]: lines for job, lines in zip(jobs, fetched, strict=True) if lines}
    _print_jobs([job for job in jobs if job["databaseId"] in annotated], annotated)
    rest = [job for job in jobs if job["databaseId"] not in annotated]
    with wait_ci_failed_tests.enabled(repository, lambda: logs_dir):
        details = wait_ci_failed_tests.describe_failures([(job, "job") for job in rest], "github")
    _print_jobs(rest, details.lines)
    return set(annotated) | details.saved


def _print_jobs(jobs: collections.abc.Sequence[Job], lines: collections.abc.Mapping[int, list[str]]) -> None:
    for job in jobs:
        job_id = job["databaseId"]
        print(f"- ジョブ: {job.get('name', job_id)}（{job.get('conclusion')}）", flush=True)
        for line in lines.get(job_id, ()):
            print(line, flush=True)
