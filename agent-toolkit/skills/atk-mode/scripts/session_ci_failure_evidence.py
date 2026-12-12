import base64
import io
import json
import re
import subprocess
import tomllib
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

import yaml
from agent_toolkit._common import display_time, process_tree

_GITHUB_RUN = re.compile(r"https://github\.com/([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)/actions/runs/([0-9]+)")
_OID = re.compile(r"[0-9a-f]{40}")
_FAILURE = {"failure", "timed_out"}
_DOTFILES_AGGREGATION = "必須checkの全実行結果確認"
_HOOK_FIELDS = ("id", "entry", "args", "files", "exclude", "types", "types_or", "exclude_types", "stages")
_MAX_JUNIT_BYTES = 8 * 1024 * 1024
_NODE_ID = re.compile(r"(?m)^(?:CPU上限: |FAILED |ERROR )?([^\n :]+\.py::.+?)(?=: | - |\r?$)")
_PYTEST_TRACE = re.compile(r"(?m)^([\w./-]+\.py):[0-9]+: in (\w+)$")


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
        raise ValueError("commit前検査の設定にreposの一覧がない")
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
            findings["pyfltr"] = {"missing": "commit時点のpyfltr設定を取得できない"}
    return findings


def _positive_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _failure_jobs(repo: str, pages: Any, commit: str) -> tuple[list[dict[str, Any]], list[str]]:
    if (
        not isinstance(pages, list)
        or not pages
        or not all(isinstance(page, dict) and isinstance(page.get("jobs"), list) for page in pages)
    ):
        raise ValueError("初回試行のジョブ一覧を取得できない")
    jobs = [job for page in pages for job in page["jobs"]]
    if len(jobs) != pages[0].get("total_count"):
        raise ValueError("初回試行のジョブ一覧の一部を取得できない")
    failures = []
    aggregated = []
    for job in jobs:
        if not isinstance(job, dict) or job.get("conclusion") not in _FAILURE:
            continue
        name, identifier = job.get("name"), job.get("id")
        if not isinstance(name, str) or not _positive_integer(identifier) or job.get("head_sha") != commit:
            raise ValueError("失敗ジョブを初回試行のcommitに対応付けられない")
        steps = [
            step["name"]
            for step in (job.get("steps") or ())
            if isinstance(step, dict) and step.get("conclusion") in _FAILURE and isinstance(step.get("name"), str)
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


def _junit_nodes(data: bytes) -> tuple[list[str], int]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        documents = [entry for entry in archive.infolist() if entry.filename.endswith(".xml")]
        if not documents or sum(entry.file_size for entry in documents) > _MAX_JUNIT_BYTES:
            raise ValueError("JUnit XMLが無いか読み取り上限を超えた")
        nodes: set[str] = set()
        unresolved = 0
        for document in documents:
            xml = archive.read(document).decode("utf-8")
            if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
                raise ValueError("DTDを含むJUnit XMLは読み取らない")
            root = ET.fromstring(xml)  # noqa: S314
            for case in root.iter("testcase"):
                diagnoses = [item for item in case if item.tag in {"failure", "error"}]
                if not diagnoses:
                    continue
                found = {node for diagnosis in diagnoses for node in _NODE_ID.findall(diagnosis.text or "")}
                for prop in case.findall("properties/property"):
                    if prop.get("name") in {"nodeid", "node_id"} and (node := prop.get("value")) and ".py::" in node:
                        found.add(node)
                if not found and (name := case.get("name")):
                    classname = case.get("classname", "")
                    for diagnosis in diagnoses:
                        for path, function in _PYTEST_TRACE.findall(diagnosis.text or ""):
                            module = path.removesuffix(".py").replace("/", ".")
                            if name.partition("[")[0] != function:
                                continue
                            if classname == module:
                                found.add(f"{path}::{name}")
                            elif classname.startswith(f"{module}."):
                                classes = classname[len(module) + 1 :].replace(".", "::")
                                found.add(f"{path}::{classes}::{name}")
                if len(found) == 1:
                    nodes.update(found)
                else:
                    unresolved += 1
    return sorted(nodes), unresolved


def _artifact_prefix(repo: str, job: str) -> str | None:
    if repo == "ak110/dotfiles":
        if root_shard := re.fullmatch(r"pytest \(\d+\.\d+, (\d+)/(\d+)\)", job):
            return f"pytest-root-junit-{root_shard[1]}-of-{root_shard[2]}"
        shard = re.fullmatch(r"pytest-toolkit \(\d+\.\d+, (\d+)/(\d+)\)", job)
        if shard:
            return f"pytest-toolkit-junit-{shard[1]}-of-{shard[2]}"
        if job in {"test-windows", "test-windows (tests)"}:
            return "pytest-windows-junit-1"
        if re.fullmatch(r"pytest \(\d+\.\d+\)", job):
            return "pytest-root-junit"
    if job == "browser-e2e":
        return "browser-e2e-junit"
    if job == "pytest-root":
        return "pytest-root-junit"
    return None


def _add_junit(repo: str, run_id: str, jobs: list[dict[str, Any]]) -> None:
    pending = []
    for job in jobs:
        if prefix := _artifact_prefix(repo, job["job"]):
            pending.append((job, prefix))
        elif any("pytest" in name.casefold() and "pytest以外" not in name.casefold() for name in (job["job"], *job["steps"])):
            job["junit"] = {"missing": "このpytestジョブに対応するJUnitの名前が不明"}
    if not pending:
        return
    try:
        pages = _github(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100", paginate=True)
        artifacts = [item for page in pages for item in page["artifacts"]]
    except OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError:
        artifacts = []
    for job, name in pending:
        start, end = job["started_at"], job["completed_at"]
        matches = [
            item
            for item in artifacts
            if isinstance(item, dict)
            and item.get("name") == name
            and item.get("expired") is False
            and _positive_integer(item.get("id"))
            and _positive_integer(item.get("size_in_bytes"))
            and item["size_in_bytes"] <= _MAX_JUNIT_BYTES
            and isinstance(start, str)
            and isinstance(end, str)
            and isinstance(created := item.get("created_at"), str)
            and start <= created <= end
        ]
        if len(matches) != 1:
            job["junit"] = {"missing": "初回試行とジョブに対応するJUnitを特定できない"}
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
        except OSError, ValueError, RuntimeError, ET.ParseError, zipfile.BadZipFile, subprocess.SubprocessError:
            job["junit"] = {"missing": "JUnitを読み取れない"}


def collect(run_url: str, *, metadata_only: bool = False) -> dict[str, Any]:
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
            return {**evidence, "missing": "初回試行とcommitを対応付けられない"}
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
        if attempt.get("conclusion") not in _FAILURE:
            return {**evidence, "excluded": "初回試行は失敗していない"}
        evidence["jobs"], evidence["aggregation_jobs"] = _failure_jobs(
            repo, _github(f"{endpoint}/jobs?per_page=100", paginate=True), commit
        )
        _add_junit(repo, run_id, evidence["jobs"])
        for job in evidence["jobs"]:
            for field in ("started_at", "completed_at"):
                if isinstance(job.get(field), str):
                    job[field] = display_time.local_iso(job[field])
        try:
            evidence["pre_commit"] = _hook_configuration(repo, commit)
        except OSError, ValueError, subprocess.SubprocessError, yaml.YAMLError:
            evidence["pre_commit"] = {"missing": "失敗commitの.pre-commit-config.yamlを取得できない"}
    except OSError, TypeError, ValueError, subprocess.SubprocessError:
        evidence["missing"] = "GitHub Actionsの初回試行または失敗ジョブを取得できない"
    return evidence
