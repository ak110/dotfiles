from __future__ import annotations

import http.client
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import typing
import urllib.request

from agent_toolkit._common import atomic_file, claude_settings_sources, process_tree, session_ids
from agent_toolkit._common.diagnostic_redaction import redact_secrets


def _hooks(repo: pathlib.Path, event: str) -> list[dict[str, typing.Any]]:
    result = []
    environment = {}
    disabled = False
    for path in claude_settings_sources.paths(repo):
        if not path.exists():
            continue
        settings = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            raise ValueError(f"フック設定はオブジェクトで指定する: {path}")
        configured_env = settings.get("env", {})
        if not isinstance(configured_env, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in configured_env.items()
        ):
            raise ValueError(f"設定envは文字列のオブジェクトで指定する: {path}")
        environment.update(configured_env)
        disabled = settings.get("disableAllHooks", disabled)
        hooks = settings.get("hooks", {})
        if not isinstance(hooks, dict) or not isinstance(hooks.get(event, []), list):
            raise ValueError(f"hooksと{event}の設定形式が不正である: {path}")
        for group in hooks.get(event, []):
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError(f"{event}の登録はhooks配列を持つオブジェクトで指定する: {path}")
            for hook in group["hooks"]:
                if not isinstance(hook, dict):
                    raise ValueError(f"{event}のフックはオブジェクトで指定する: {path}")
                if hook.get("type") not in {"command", "http"} or hook.get("async"):
                    raise ValueError(f"{event}は同期commandまたはHTTPフックで指定する: {path}")
                result.append(hook)
    return [] if disabled is True else [dict(hook, _environment=environment) for hook in result]


def configured(repo: pathlib.Path, event: str = "WorktreeCreate") -> bool:
    return bool(_hooks(repo, event))


def _command_line(hook: dict[str, typing.Any], repo: pathlib.Path, *, windows: bool) -> list[str]:
    """コマンドフックを、Claude Codeと同じ方法で動かす命令を返す。

    同じ設定をClaude Codeも実行する。`args`があればシェルを通さない。Windowsの既定はGit Bashで、見つからなければPowerShellになる
    （https://code.claude.com/docs/en/hooks 、2026-12-27に確認）。 pyfltr: allow-comment(外部制約)
    """
    command = hook["command"]
    if (args := hook.get("args")) is not None:
        if not isinstance(args, list) or not all(isinstance(value, str) for value in args):
            raise ValueError("フックのargsは文字列の配列で指定する")
        return [value.replace("${CLAUDE_PROJECT_DIR}", str(repo)) for value in (command, *args)]
    powershell = hook.get("shell") == "powershell"
    if windows and not powershell:
        if (bash := _git_bash()) is not None:
            return [str(bash), "-c", command]
        powershell = True
    if powershell:
        return [shutil.which("pwsh") or "powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    return ["sh", "-c", command]


def _git_bash() -> pathlib.Path | None:
    if configured_path := os.environ.get("CLAUDE_CODE_GIT_BASH_PATH"):
        return pathlib.Path(configured_path)
    if (git := shutil.which("git")) is None:
        return None
    result = process_tree.run_with_timeout(
        [git, "--exec-path"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False
    )
    candidates = (parent / "bin" / "bash.exe" for parent in pathlib.Path(result.stdout.strip()).parents)
    return next((path for path in candidates if path.is_file()), None)


def _expand(value: str, hook: dict[str, typing.Any]) -> str:
    environment = {**os.environ, **hook["_environment"]}
    allowed = {name: environment.get(name, "") for name in hook.get("allowedEnvVars", [])}
    return re.sub(
        r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))",
        lambda match: allowed.get(match[1] or match[2], ""),
        value,
    )


def _execute(
    repo: pathlib.Path,
    event: str,
    session_id: str,
    timeout: float,
    diagnostics_directory: pathlib.Path,
    **fields: str,
) -> list[str]:
    if not session_ids.valid_session_id(session_id):
        raise ValueError("フック所有セッションは英数字・ハイフン・アンダースコアで指定する")
    payload = {"session_id": session_id, "transcript_path": "", "cwd": str(repo), "hook_event_name": event, **fields}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    output = []
    if not diagnostics_directory.is_absolute():
        raise ValueError("フック診断の保存先は呼出側が所有する絶対パスで指定する")
    diagnostics_directory.mkdir(parents=True, exist_ok=True)
    for index, hook in enumerate(_hooks(repo, event)):
        record: dict[str, typing.Any] = {"input": payload, "type": hook["type"]}
        path = diagnostics_directory / f"{event}-{index}.json"
        try:
            seconds = float(hook["timeout"]) if "timeout" in hook else timeout
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("フックのtimeoutは有限の正の値で指定する")
            if hook["type"] == "command":
                argv = _command_line(hook, repo, windows=os.name == "nt")
                env = {**os.environ, **hook["_environment"], "CLAUDE_PROJECT_DIR": str(repo)}
                completed = process_tree.run_with_timeout(
                    argv, cwd=repo, env=env, input=body, capture_output=True, timeout=seconds, check=False
                )
                stdout = completed.stdout.decode("utf-8", errors="replace")
                record.update(
                    exit_code=completed.returncode, stdout=stdout, stderr=completed.stderr.decode("utf-8", errors="replace")
                )
                if completed.returncode:
                    raise ValueError(f"{event} フックが終了{completed.returncode}: {path}")
                clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", stdout).strip()
                value = clean.splitlines()[-1] if clean else ""
            else:
                headers = {"Content-Type": "application/json", **hook.get("headers", {})}
                headers = {key: _expand(value, hook) for key, value in headers.items()}
                request = urllib.request.Request(hook["url"], data=body, headers=headers, method="POST")
                with urllib.request.urlopen(request, timeout=seconds) as response:
                    stdout = response.read().decode("utf-8")
                record.update(exit_code=0, stdout=stdout, stderr="")
                decoded = json.loads(stdout) if stdout.strip() else {}
                if not isinstance(decoded, dict):
                    raise ValueError("HTTPフックの応答はJSONオブジェクトで指定する")
                specific = decoded.get("hookSpecificOutput", {})
                if not isinstance(specific, dict):
                    raise ValueError("HTTPフックのhookSpecificOutputはJSONオブジェクトで指定する")
                value = specific.get("worktreePath", "") if specific.get("hookEventName") == event else ""
                if not isinstance(value, str):
                    raise ValueError("HTTPフックのworktreePathは文字列で指定する")
            output.append(value)
        except (OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException) as error:
            record["error"] = str(error)
            raise ValueError(f"{event} フックが失敗した。途中資源を保持した: {path}: {error}") from error
        finally:
            for key in ("stdout", "stderr", "error"):
                if isinstance(record.get(key), str):
                    record[key] = redact_secrets(record[key])
            atomic_file.atomic_write(path, json.dumps(record, ensure_ascii=False) + "\n")
    return output


def create(
    repo: pathlib.Path,
    name: str,
    session_id: str,
    timeout: float = 600,
    *,
    diagnostics_directory: pathlib.Path,
) -> pathlib.Path:
    values = _execute(repo, "WorktreeCreate", session_id, timeout, diagnostics_directory, name=name)
    if not values or not values[-1]:
        raise ValueError("WorktreeCreateフックが作成先を返さなかった")
    path = pathlib.Path(values[-1])
    if path.is_absolute() and any(part in {".", ".."} for part in values[-1].replace("\\", "/").split("/")):
        raise ValueError(f"WorktreeCreateフックの絶対作成先が正規化されていない: {path}")
    if not path.is_absolute():
        path = repo / path
    if path.is_relative_to(repo):
        current = repo
        for part in path.relative_to(repo).parts:
            current /= part
            if current.is_symlink():
                raise ValueError(f"WorktreeCreateフックの作成先がリポジトリ内のシンボリックリンクを経由している: {current}")
    if not path.is_dir():
        raise ValueError(f"WorktreeCreateフックの返却先がディレクトリではない: {path}")
    return path.resolve()


def remove(
    repo: pathlib.Path,
    path: pathlib.Path,
    session_id: str,
    timeout: float = 600,
    *,
    diagnostics_directory: pathlib.Path,
) -> None:
    if not path.exists():
        return
    try:
        _execute(repo, "WorktreeRemove", session_id, timeout, diagnostics_directory, worktree_path=str(path))
    except ValueError:
        if path.exists():
            raise
    if path.exists():
        raise ValueError(f"WorktreeRemoveフックの後も作成先が残っている: {path}")
