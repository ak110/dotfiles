import base64
import io
import json
import re
import subprocess
import tomllib
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator
from typing import Any, cast

import yaml
from agent_toolkit._atk import commit_ci
from agent_toolkit._common import display_time, process_tree
from session_ci_job_cache import JobCache

_GITHUB_RUN = re.compile(r"https://github\.com/([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)/actions/runs/([0-9]+)")
_OID = re.compile(r"[0-9a-f]{40}")
_DOTFILES_AGGREGATION = "必須checkの全実行結果確認"
_HOOK_FIELDS = ("id", "entry", "args", "files", "exclude", "types", "types_or", "exclude_types", "stages")
_MAX_JUNIT_BYTES = 8 * 1024 * 1024
_MAX_XML_BYTES = 64 * 1024 * 1024
_NODE_ID = re.compile(r"(?m)^(?:CPU上限: |FAILED |ERROR )?([^\n :]+\.py::.+?)(?=: | - |\r?$)")
_TEST_MODULE = re.compile(r"(?:.*\.)?(?:test_[^.]*|[^.]*_test)(?=\.|$)")
_PATH_SEPARATOR = re.compile(r"(?<!^)(?<!\.)\.")
_PYTEST_TRACE = re.compile(r"(?m)^([\w./-]+\.py):[0-9]+:")
_PYTHON_TRACE = re.compile(r'(?m)^[ |]*File "([^"\n]+\.py)", line [0-9]+, in ')


def _failed(record: dict[str, Any]) -> bool:
    return commit_ci.conclusion_state(record.get("conclusion")) is commit_ci.State.FAILURE


def _github(endpoint: str, *, paginate: bool = False) -> Any:
    paging = ["--paginate", "--slurp"] if paginate else []
    return json.loads(
        process_tree.run_with_timeout(
            ["gh", "api", "--hostname", "github.com", *paging, endpoint],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=20,
        ).stdout
    )


def _repository_text(repo: str, path: str, commit: str) -> str:
    result = _github(f"repos/{repo}/contents/{path}?ref={commit}")
    content = result.get("content") if isinstance(result, dict) and result.get("encoding") == "base64" else None
    if not isinstance(content, str):
        raise ValueError("設定ファイルの内容を取得できない")
    return base64.b64decode(content).decode("utf-8")


def _hook_configuration(repo: str, commit: str) -> dict[str, Any]:
    config = yaml.safe_load(_repository_text(repo, ".pre-commit-config.yaml", commit))
    if not isinstance(config, dict) or not isinstance(repositories := config.get("repos"), list):
        raise ValueError("コミット前検査の設定にreposの一覧がない")
    hooks = [
        {"repo": item.get("repo"), **{field: hook[field] for field in _HOOK_FIELDS if field in hook}}
        for item in repositories
        if isinstance(item, dict) and isinstance(item.get("hooks"), list)
        for hook in item["hooks"]
        if isinstance(hook, dict) and isinstance(hook.get("id"), str)
    ]
    findings: dict[str, Any] = {"hooks": hooks, "default_stages": config.get("default_stages")}
    commands = [hook for hook in hooks if any("pyfltr" in str(hook.get(key, "")) for key in ("id", "entry"))]
    if commands:
        try:
            project = tomllib.loads(_repository_text(repo, "pyproject.toml", commit))
            pyfltr = project.get("tool", {}).get("pyfltr", {})
            findings["pyfltr"] = {
                "declared_fast_commands": sorted(
                    {
                        *(
                            name.removesuffix("-fast")
                            for name, value in pyfltr.items()
                            if name.endswith("-fast") and value is True
                        ),
                        *(
                            name
                            for name, spec in pyfltr.get("custom-commands", {}).items()
                            if isinstance(spec, dict) and spec.get("fast") is True
                        ),
                    }
                ),
                "pytest_fast_targets": pyfltr.get("pytest-fast-targets"),
                "effective_invocation_missing": "宣言からブランチ・対象パス・実行済み検証の条件は確定できない",
            }
        except OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError:
            findings["pyfltr"] = {"missing": "コミット時点のpyfltr設定を取得できない"}
    return findings


def _positive_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _paged(pages: Any, field: str) -> list[Any]:
    if (
        not isinstance(pages, list)
        or not pages
        or not all(isinstance(page, dict) and isinstance(page.get(field), list) for page in pages)
    ):
        raise ValueError(f"{field}の一覧を取得できない")
    items = [item for page in pages for item in page[field]]
    if len(items) != pages[0].get("total_count"):
        raise ValueError(f"{field}の一覧の一部を取得できない")
    return items


def _failure_jobs(repo: str, pages: Any, commit: str) -> tuple[list[dict[str, Any]], list[str]]:
    jobs = _paged(pages, "jobs")
    failures = []
    aggregated = []
    for job in jobs:
        if not isinstance(job, dict) or not _failed(job):
            continue
        name, identifier = job.get("name"), job.get("id")
        if not isinstance(name, str) or not _positive_integer(identifier) or job.get("head_sha") != commit:
            raise ValueError("失敗ジョブを初回試行のコミットに対応付けられない")
        steps = [
            step["name"]
            for step in (job.get("steps") or ())
            if isinstance(step, dict) and _failed(step) and isinstance(step.get("name"), str)
        ]
        if repo == "ak110/dotfiles" and steps == [_DOTFILES_AGGREGATION]:
            aggregated.append(name)
            continue
        failures.append(
            {
                "job": name,
                "job_id": identifier,
                "steps": steps,
                "conclusion": job["conclusion"],
                "started_at": job.get("started_at"),
                "completed_at": job.get("completed_at"),
            }
        )
    return failures, aggregated


def _failed_cases(stream: io.TextIOWrapper) -> Iterator[ET.Element]:
    parser = ET.XMLPullParser(events=("end",))
    tail = ""
    while chunk := stream.read(65536):
        scan = tail + chunk
        if "<!DOCTYPE" in scan or "<!ENTITY" in scan or "\x00" in scan:
            raise ValueError("DTDを含むJUnit XMLは読み取らない")
        tail = scan[-8:]
        parser.feed(chunk)
        for _, element in cast(Iterator[tuple[str, ET.Element]], parser.read_events()):
            if element.tag == "testcase":
                if element.find("failure") is not None or element.find("error") is not None:
                    yield element
                element.clear()
    parser.close()


def _normalize_node(node: str) -> str:
    path, _, test = node.partition("::")
    return path.replace("\\", "/") + "::" + test


def _named_node(case: ET.Element) -> str | None:
    classname, name = case.get("classname", ""), case.get("name", "")
    if not classname and any(item.get("message") == "collection failure" for item in case):
        return _PATH_SEPARATOR.sub("/", name) + ".py"
    if not name or (module := _TEST_MODULE.match(classname)) is None:
        return None
    classes = classname[module.end() :].replace(".", "::")
    return f"{_PATH_SEPARATOR.sub('/', module[0])}.py{classes}::{name}"


def _case_nodes(case: ET.Element) -> set[str]:
    if (named := _named_node(case)) is not None:
        return {named}
    texts = [item.text or "" for item in case if item.tag in {"failure", "error"}]
    found = {_normalize_node(node) for text in texts for node in _NODE_ID.findall(text)}
    for prop in case.findall("properties/property"):
        if prop.get("name") in {"nodeid", "node_id"} and (node := prop.get("value")) and ".py::" in node:
            found.add(_normalize_node(node))
    if found or not (name := case.get("name")):
        return found
    classname = case.get("classname", "")
    for text in texts:
        trace = text.replace("\\", "/")
        paths = _PYTEST_TRACE.findall(trace)
        for frame in _PYTHON_TRACE.findall(trace):
            parts = classname.split(".")
            while parts:
                relative = "/".join(parts) + ".py"
                if frame == relative or frame.endswith("/" + relative):
                    paths.append(relative)
                    break
                parts.pop()
        for path in paths:
            module = path.removesuffix(".py").replace("/", ".")
            if classname == module or classname.startswith(module + "."):
                classes = classname[len(module) :].replace(".", "::")
                found.add(f"{path}{classes}::{name}")
    return found


def _junit_nodes(data: bytes) -> tuple[list[str], int]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        documents = [entry for entry in archive.infolist() if entry.filename.endswith(".xml")]
        if not documents or sum(entry.file_size for entry in documents) > _MAX_XML_BYTES:
            raise ValueError("JUnit XMLが無いか読み取り上限を超えた")
        nodes: set[str] = set()
        unresolved = 0
        for document in documents:
            with archive.open(document) as raw, io.TextIOWrapper(raw, encoding="utf-8") as stream:
                for case in _failed_cases(stream):
                    found = _case_nodes(case)
                    if len(found) == 1:
                        nodes.update(found)
                    else:
                        unresolved += 1
    return sorted(nodes), unresolved


def _artifact_prefix(repo: str, job: str) -> str | None:
    if repo == "ak110/dotfiles":
        # 再利用ワークフローのジョブの名前には、呼び出し側のジョブの名前が前に付く。 pyfltr: allow-comment(外部制約)
        job = job.rpartition(" / ")[2]
        if root_shard := re.fullmatch(r"pytest \(\d+\.\d+, (\d+)/(\d+)\)", job):
            return f"pytest-root-junit-{root_shard[1]}-of-{root_shard[2]}"
        shard = re.fullmatch(r"pytest-toolkit \(\d+\.\d+, (\d+)/(\d+)\)", job)
        if shard:
            return f"pytest-toolkit-junit-{shard[1]}-of-{shard[2]}"
        if browser_shard := re.fullmatch(r"browser-e2e \((\d+)/(\d+)\)", job):
            return f"browser-e2e-junit-{browser_shard[1]}-of-{browser_shard[2]}"
        if windows_shard := re.fullmatch(r"test-windows \(tests, (\d+)/(\d+)\)", job):
            return f"pytest-windows-junit-{windows_shard[1]}-of-{windows_shard[2]}-1"
        if job in {"test-windows", "test-windows (tests)"}:
            return "pytest-windows-junit-1"
        if re.fullmatch(r"pytest \(\d+\.\d+\)", job):
            return "pytest-root-junit"
    if job == "browser-e2e":
        return "browser-e2e-junit"
    if job == "pytest-root":
        return "pytest-root-junit"
    return None


def _add_junit(repo: str, run_id: str, jobs: list[dict[str, Any]]) -> bool:
    pending = []
    for job in jobs:
        if prefix := _artifact_prefix(repo, job["job"]):
            pending.append((job, prefix))
        elif any("pytest" in name.casefold() and "pytest以外" not in name.casefold() for name in (job["job"], *job["steps"])):
            job["junit"] = {"missing": "このpytestジョブに対応するJUnitの名前が不明"}
    if not pending:
        return True
    try:
        artifacts = _paged(_github(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100", paginate=True), "artifacts")
    except OSError, ValueError, subprocess.SubprocessError:
        for job, _ in pending:
            job["junit"] = {"missing": "JUnitの成果物一覧を取得できない"}
        return False
    complete = True
    for job, name in pending:
        start, end = job["started_at"], job["completed_at"]
        named = [item for item in artifacts if isinstance(item, dict) and item.get("name") == name]
        matching_time = [
            item
            for item in named
            if isinstance(start, str)
            and isinstance(end, str)
            and isinstance(created := item.get("created_at"), str)
            and start <= created <= end
        ]
        matches = [item for item in matching_time if item.get("expired") is False]
        if not named:
            reason = "JUnitの成果物が見つからない"
        elif not matching_time:
            reason = "JUnitの作成時刻を初回ジョブの実行時間と照合できない"
        elif all(item.get("expired") is True for item in matching_time):
            reason = "JUnitの成果物が期限切れ"
        elif len(matches) != 1 or not _positive_integer(matches[0].get("id")):
            reason = "初回試行とジョブに対応するJUnitを特定できない"
        elif not _positive_integer(matches[0].get("size_in_bytes")) or matches[0]["size_in_bytes"] > _MAX_JUNIT_BYTES:
            reason = "JUnitのアーカイブの大きさが不明か上限を超えた"
        else:
            reason = None
        if reason:
            job["junit"] = {"missing": reason}
            continue
        identifier = matches[0]["id"]
        try:
            data = process_tree.run_with_timeout(
                ["gh", "api", "--hostname", "github.com", f"repos/{repo}/actions/artifacts/{identifier}/zip"],
                capture_output=True,
                check=True,
                timeout=20,
            ).stdout
            if len(data) > _MAX_JUNIT_BYTES:
                raise ValueError("JUnitアーカイブの読み取り上限を超えた")
            nodes, unresolved = _junit_nodes(data)
            job["junit"] = {"artifact_id": identifier, "node_ids": nodes, "unresolved_node_count": unresolved}
            if not nodes:
                job["junit"]["missing"] = "失敗した試験のnode IDを特定できない" if unresolved else "JUnitに失敗した試験がない"
        except (
            OSError,
            ValueError,
            EOFError,
            RuntimeError,
            ET.ParseError,
            zipfile.BadZipFile,
            zlib.error,
            subprocess.SubprocessError,
        ):
            job["junit"] = {"missing": "JUnitを読み取れない"}
            complete = False
    return complete


def collect(run_url: str, *, metadata_only: bool = False, job_cache: JobCache | None = None) -> dict[str, Any]:
    match = _GITHUB_RUN.fullmatch(run_url)
    if match is None:
        return {"missing": "取得に対応するGitHub Actions実行URLではない"}
    repo, run_id = match.groups()
    if any(component in {".", ".."} for component in repo.split("/")):
        return {"missing": "GitHub Actions実行URLに有効なリポジトリ名がない"}
    endpoint = f"repos/{repo}/actions/runs/{run_id}/attempts/1"
    evidence: dict[str, Any] = {"repository": repo, "attempt": 1}
    try:
        attempt = _github(endpoint)
        commit = attempt.get("head_sha") if isinstance(attempt, dict) else None
        if (
            not isinstance(commit, str)
            or _OID.fullmatch(commit) is None
            or attempt.get("id") != int(run_id)
            or attempt.get("run_attempt") != 1
        ):
            return {**evidence, "missing": "初回試行とコミットを対応付けられない"}
        evidence["commit"] = commit
        for name in ("workflow_id", "run_number"):
            if _positive_integer(attempt.get(name)):
                evidence[name] = attempt[name]
        for name in ("event", "head_branch"):
            if isinstance(attempt.get(name), str) and attempt[name]:
                evidence[name] = attempt[name]
        if isinstance(head_repo := attempt.get("head_repository"), dict) and _positive_integer(head_repo.get("id")):
            evidence["head_repository_id"] = head_repo["id"]
        if isinstance(pulls := attempt.get("pull_requests"), list) and len(pulls) == 1:
            pull = pulls[0]
            if isinstance(pull, dict) and _positive_integer(pull.get("number")):
                evidence["pull_request"] = pull["number"]
        if metadata_only:
            return evidence
        if not _failed(attempt):
            return {**evidence, "excluded": "初回試行は失敗していない"}
        if attempt.get("status") != "completed":
            job_cache = None
        saved = job_cache.read(run_url, commit) if job_cache else None
        if saved is None:
            jobs, aggregated = _failure_jobs(repo, _github(f"{endpoint}/jobs?per_page=100", paginate=True), commit)
            saved = {"jobs": jobs, "aggregation_jobs": aggregated}
            if _add_junit(repo, run_id, jobs) and job_cache:
                job_cache.save(run_url, commit, saved)
        else:
            jobs = saved["jobs"]
            aggregated = saved["aggregation_jobs"]
        evidence["jobs"] = [dict(job) for job in jobs]
        evidence["aggregation_jobs"] = aggregated
        for job in evidence["jobs"]:
            for field in ("started_at", "completed_at"):
                if isinstance(job.get(field), str):
                    job[field] = display_time.local_iso(job[field])
        try:
            evidence["pre_commit"] = _hook_configuration(repo, commit)
        except OSError, ValueError, subprocess.SubprocessError, yaml.YAMLError:
            evidence["pre_commit"] = {"missing": "失敗コミットの.pre-commit-config.yamlを取得できない"}
    except OSError, TypeError, ValueError, subprocess.SubprocessError:
        evidence["missing"] = "GitHub Actionsの初回試行または失敗ジョブを取得できない"
    return evidence
