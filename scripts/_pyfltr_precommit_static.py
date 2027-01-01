import hashlib
import json
import os
import pathlib
import subprocess
import sys

import _pyfltr_precommit_selection as selection
from agent_toolkit._atk import run_command, verification_inputs
from agent_toolkit._common import inherited_venv, process_tree
from agent_toolkit._git import command as git_command

STATIC_RECORD_ENV = "DOTFILES_PRECOMMIT_STATIC_RECORD"


def static_inputs(
    pyfltr: str, files: list[str], attributes: verification_inputs.Attributes | None = None
) -> dict[str, object] | None:
    root = pathlib.Path.cwd()
    env = static_environment()
    try:
        state = git_command.run(["diff", "--quiet"], cwd=root, env=os.environ, timeout=selection.QUERY_TIMEOUT_SECONDS)
        if state.returncode:
            return None
        tree = git_command.run(
            ["write-tree"],
            cwd=root,
            env=os.environ,
            capture_output=True,
            text=True,
            timeout=selection.QUERY_TIMEOUT_SECONDS,
        )
        if tree.returncode:
            return None
        untracked = git_command.run(
            ["ls-files", "-z", "--others", "--exclude-standard"],
            cwd=root,
            env=os.environ,
            capture_output=True,
            timeout=selection.QUERY_TIMEOUT_SECONDS,
        )
        if untracked.returncode or untracked.stdout:
            return None
        if attributes is None:
            attributes = run_command.verification_input_attributes([pyfltr], root)
        if attributes is None:
            return None
        settings = process_tree.run_with_timeout(
            [pyfltr, "config", "list", "--global", "--output-format", "json"],
            cwd=root,
            env=env,
            capture_output=True,
            timeout=selection.QUERY_TIMEOUT_SECONDS,
        )
        if settings.returncode:
            return None
        conditions = {key: value for key, value in env.items() if key != "GIT_INDEX_FILE"}
        return {
            "tree": tree.stdout.strip(),
            "files": sorted(files),
            "inputs": attributes,
            "global_config": hashlib.sha256(settings.stdout).hexdigest(),
            "conditions": run_command.execution_conditions(conditions),
        }
    except OSError, ValueError, subprocess.SubprocessError:
        return None


def static_environment() -> dict[str, str]:
    env = dict(os.environ)
    inherited_venv.strip_distribution_pythonpath(env, keep_under=pathlib.Path.cwd())
    env.pop(STATIC_RECORD_ENV, None)
    env["PRE_COMMIT"] = "1"
    env.setdefault("PREK_HOOK_STAGE", "pre-commit")
    return env


def has_static_result(pyfltr: str, files: list[str], saved: str) -> bool:
    path = pathlib.Path(saved)
    if not path.is_absolute():
        return False
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
        current = static_inputs(pyfltr, files)
        matches = current is not None and current == recorded
    except OSError, ValueError:
        return False
    if matches:
        print(f"pyfltr-precommit: 同じ対象の静的検証を再利用する: {path}", file=sys.stderr)
    return matches
