from __future__ import annotations

import hashlib
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from typing import Any, Literal, TypedDict

from agent_toolkit._common import ci_cache, json_lines, process_tree
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.state_paths import state_dir
from check_function_hooks_types import MATCH_LABEL, _bundled_types, worktree_definitions

from pytools._internal.common import atomic_write_json

_TYPES = "function-hooks-types"
_PLUGINS = "claude-plugin-validate"
_PYFLTR = ("uv", "run", "--frozen", "pyfltr")
_HOOK_TESTS = (sys.executable, str(pathlib.Path(__file__).with_name("run_hook_tests.py")))
_RUN_ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
_HOOK_SOURCES = (":(glob)agent-toolkit/hooks/**/*.ts", ":(glob)agent-toolkit/hooks/**/*.tsx")
_COMMON_ENV = {
    "APPDATA",
    "CI",
    "CLAUDE_CONFIG_DIR",
    "HOME",
    "LANG",
    "LOCALAPPDATA",
    "PATH",
    "PYFLTR_GLOBAL_CONFIG",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
}
_COMMON_PREFIXES = ("UV_", "PYTHON", "LC_", "XDG_")
_TYPE_PREFIXES = ("NODE_", "NPM_CONFIG_", "npm_config_", "COREPACK_")


def _run(repo: pathlib.Path, *args: str, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
    environment = {key: value for key, value in os.environ.items() if key not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}}
    return process_tree.run_with_timeout(
        args, cwd=repo, env=environment, text=True, encoding="utf-8", capture_output=True, timeout=timeout
    )


def _output(repo: pathlib.Path, *args: str) -> str:
    result = _run(repo, *args, timeout=30)
    result.check_returncode()
    return result.stdout


def error_detail(error: BaseException) -> str:
    lines = []
    current: BaseException | None = error
    while current is not None:
        lines.append(f"{type(current).__name__}: {current}")
        if isinstance(current, subprocess.CalledProcessError | subprocess.TimeoutExpired):
            outputs = (
                value.decode("utf-8", "replace") if isinstance(value, bytes) else value or ""
                for value in (current.stdout, current.stderr)
            )
            lines += [text.strip() for text in outputs if text.strip()]
        current = current.__cause__
    return "\n".join(lines)


def _tree(repo: pathlib.Path, head: str) -> str:
    if _output(repo, "git", "rev-parse", "HEAD").strip() != head or _output(repo, "git", "status", "--porcelain").strip():
        raise ValueError(Check.MISTAKE.explain("CI外の検査中に候補のHEADまたは作業ツリーが変わった"))
    return _output(repo, "git", "rev-parse", f"{head}^{{tree}}").strip()


def _claude_version(repo: pathlib.Path) -> str:
    version = re.match(r"(\d+\.\d+\.\d+)\b", _output(repo, "claude", "--version").strip(), re.ASCII)
    if version is None:
        raise ValueError("PATH上のClaude Codeのバージョンを確認できない")
    return version[1]


def _digest(path: pathlib.Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _type_inputs(repo: pathlib.Path) -> list[str]:
    if explicit := os.environ.get("FUNCTION_HOOKS_TYPES"):
        paths = [repo / explicit]
    else:
        paths = worktree_definitions(repo)
        if not paths:
            paths, _ = _bundled_types()
    if not paths:
        raise ValueError("再利用に必要な型入力が不明")
    return [_digest(path) for path in dict.fromkeys(path.resolve() for path in paths)]


def _relevant_environment(command: str) -> dict[str, str]:
    names, prefixes = _COMMON_ENV, _COMMON_PREFIXES
    if command == _TYPES:
        names = names | {"FUNCTION_HOOKS_TYPES"}
        prefixes += _TYPE_PREFIXES
    return {
        key: value
        for key, value in os.environ.items()
        if (key in names or key.startswith(prefixes)) and key != "UV_PROJECT_ENVIRONMENT"
    }


def _environment(repo: pathlib.Path, command: str, version: str) -> str | None:
    try:
        if any(os.environ.get(key) for key in ("PYTHONPATH", "UV_PROJECT", "UV_WORKING_DIR", "BASH_ENV", "NODE_OPTIONS")):
            return None
        scopes = _HOOK_SOURCES if command == _TYPES else (":(glob)**/.claude-plugin/**",)
        if _output(repo, "git", "ls-files", "--others", "--ignored", "--exclude-standard", "--", *scopes).strip():
            return None
        tools = ("uv", "claude", "node", "npm", "npx") if command == _TYPES else ("uv", "claude", "/bin/bash")
        binaries = []
        for tool in tools:
            path = shutil.which(tool)
            if path is None or not pathlib.Path(path).is_absolute():
                return None
            actual = pathlib.Path(path).resolve(strict=True)
            stat = actual.stat()
            binaries.append((path, str(actual), stat.st_size, stat.st_mtime_ns, _digest(actual)))
        evidence = (
            platform.platform(),
            _relevant_environment(command),
            version,
            binaries,
            _output(repo, "uv", "run", "--frozen", "python", "--version").strip(),
            _output(repo, *_PYFLTR, "--version").strip(),
            _output(repo, *_PYFLTR, "config", "list", "--all", "--output-format", "json"),
            _type_inputs(repo) if command == _TYPES else [],
        )
        return hashlib.sha256(json.dumps(evidence, ensure_ascii=True, sort_keys=True).encode()).hexdigest()
    except OSError, subprocess.SubprocessError, ValueError:
        return None


class _PytestOptions(TypedDict):
    known: Literal[True]
    basetemp: None
    workers: None
    maxfail: None


class _VerificationInput(TypedDict):
    mode: Literal["run"]
    targets: list[str]
    commands: list[str]
    enable: None
    disable: None
    always_targets: Literal[True]
    changed_since: Literal[False]
    only_failed: Literal[False]
    from_run: Literal[False]
    non_pytest_tool_options_supplied: Literal[False]
    additional_options_known: Literal[True]
    no_fix: Literal[False]
    pytest_options: _PytestOptions


def _records(output: str) -> Iterator[dict[str, Any]]:
    """項目はpyfltrのバージョンで増えるため固定しない。 pyfltr: allow-comment(外部制約)"""
    for line in json_lines.split_lines(output):
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("pyfltrのJSONLレコードが不正")
        yield record


def _verification_input(command: str) -> _VerificationInput:
    return {
        "mode": "run",
        "targets": [],
        "commands": [command],
        "enable": None,
        "disable": None,
        "always_targets": True,
        "changed_since": False,
        "only_failed": False,
        "from_run": False,
        "non_pytest_tool_options_supplied": False,
        "additional_options_known": True,
        "no_fix": False,
        "pytest_options": {"known": True, "basetemp": None, "workers": None, "maxfail": None},
    }


def _archived(repo: pathlib.Path, command: str, run_id: str, version: str, *, fresh: bool) -> str | None:
    try:
        if _RUN_ID.fullmatch(run_id) is None:
            return "pyfltrのrun IDが不正"
        result = json.loads(_output(repo, *_PYFLTR, "show-run", run_id, "--output-format", "json"))
        meta = result["meta"]
        if (
            result["run_id"] != run_id
            or meta["run_id"] != run_id
            or meta["status"] != "completed"
            or type(meta["exit_code"]) is not int
            or meta["exit_code"] != 0
            or meta["commands"] != [command]
            or json.dumps(meta["verification_input"], sort_keys=True)
            != json.dumps(_verification_input(command), sort_keys=True)
            or (fresh and (not pathlib.Path(meta["cwd"]).is_absolute() or pathlib.Path(meta["cwd"]).resolve() != repo))
            or [(item["command"], item["status"]) for item in result["commands"]] != [(command, "succeeded")]
        ):
            return "検査が実行され成功した記録がない"
        if command == _TYPES:
            output = _output(
                repo, *_PYFLTR, "show-run", run_id, f"--commands={command}", "--output", "--output-format", "jsonl"
            )
            chunks = (
                item["content"] for item in _records(output) if item.get("kind") == "output" and item["command"] == command
            )
            lines = [line for chunk in chunks for line in chunk.splitlines()]
            if f"{MATCH_LABEL}{version}" not in lines:
                return f"暫定成功: PATH上のClaude Code {version}と型のバージョンが一致した記録がない"
    except (AttributeError, KeyError, OSError, subprocess.SubprocessError, TypeError, ValueError) as error:
        return f"pyfltrの実行記録を取得または照合できない: {error_detail(error)}"
    return None


def _check_args(command: str) -> tuple[str, ...]:
    return ("run", f"--commands={command}", "--no-cache", "--output-format", "jsonl")


def _execute(repo: pathlib.Path, command: str, version: str) -> str:
    result = _run(repo, *_PYFLTR, *_check_args(command))
    if result.returncode:
        detail = (result.stdout + result.stderr).strip()
        raise ValueError(f"{command}: pyfltrの終了コード {result.returncode}\n{detail}")
    try:
        (run_id,) = (item["run_id"] for item in _records(result.stdout) if item.get("kind") == "header")
        if not isinstance(run_id, str):
            raise ValueError("run IDが文字列ではない")
    except (KeyError, ValueError) as error:
        raise ValueError(f"{command}: pyfltrのrun IDを取得できない") from error
    if failure := _archived(repo, command, run_id, version, fresh=True):
        raise ValueError(f"{command}: {failure} (pyfltr run {run_id})")
    return run_id


def _record_path(tree: str, command: str) -> pathlib.Path:
    return state_dir() / "release-verification" / tree / f"{command}.json"


def _reusable(repo: pathlib.Path, path: pathlib.Path, tree: str, command: str, environment: str, version: str) -> str | None:
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        run_id = entry["run_id"]
        expected = _record(tree, command, environment, run_id)
        if entry == expected and _archived(repo, command, run_id, version, fresh=False) is None:
            return run_id
    except KeyError, OSError, TypeError, ValueError:
        pass
    return None


def _record(tree: str, command: str, environment: str, run_id: str) -> dict[str, str]:
    return {"tree": tree, "command": command, "environment": environment, "run_id": run_id}


@ci_cache.in_use()
def verify(repo: pathlib.Path, head: str) -> None:
    repo = repo.resolve()
    tree = _tree(repo, head)
    try:
        version = _claude_version(repo)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError(f"{_TYPES}: PATH上のClaude Codeのバージョンを確認できない: {error}") from error
    _output(repo, *_HOOK_TESTS)
    for command in (_TYPES, _PLUGINS):
        path = _record_path(tree, command)
        environment = _environment(repo, command, version)
        reused = _reusable(repo, path, tree, command, environment, version) if environment else None
        run_id = reused or _execute(repo, command, version)
        _tree(repo, head)
        if _claude_version(repo) != version or (environment and _environment(repo, command, version) != environment):
            raise ValueError(Check.MISTAKE.explain(f"{command}: 検査中に環境が変わった (pyfltr run {run_id})"))
        if environment and (reused or atomic_write_json(path, _record(tree, command, environment, run_id))):
            source = f"、照合記録 {path}"
        else:
            source = "、環境を照合できる成功記録なし"
        action = "再利用" if reused else "実行"
        print(f"{command}: {action}成功 (ツリー {tree}、pyfltr run {run_id}{source})", file=sys.stderr)
