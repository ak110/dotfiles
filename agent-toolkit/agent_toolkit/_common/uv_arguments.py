from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

_PYTHON_TOKEN_PATTERN = re.compile(r"^python[0-9.]*(?:\.exe)?$", re.IGNORECASE)


_UV_TERMINAL_OPTIONS: frozenset[str] = frozenset({"--help", "-h", "--version", "-V"})


_UV_GLOBAL_OPTIONS_WITH_VALUE: frozenset[str] = frozenset(
    {
        "--allow-insecure-host",
        "--cache-dir",
        "--color",
        "--config-file",
        "--directory",
        "--project",
    }
)
"""長形と短縮形の双方を保持する。
`sudo`・`env`・`xargs`・`timeout`が表を持たず`-`始まりトークンで一律に実行位置未確定へ倒すのに対し、`uv`だけがオプシ
ョン表を持つのは、導入済みのuvの`--help`出力からオプション全体を一次資料として取得できるためである。
pyfltr: allow-comment(判断の理由)
"""


_UV_GLOBAL_OPTIONS_WITHOUT_VALUE: frozenset[str] = frozenset(
    {
        "--managed-python",
        "--no-cache",
        "--no-config",
        "--no-managed-python",
        "--no-progress",
        "--no-python-downloads",
        "--offline",
        "--quiet",
        "--system-certs",
        "--verbose",
        "-n",
        "-q",
        "-v",
    }
)


_UV_RUN_OPTIONS_WITH_VALUE: frozenset[str] = frozenset(
    {
        "--allow-insecure-host",
        "--cache-dir",
        "--color",
        "--config-file",
        "--config-setting",
        "--config-settings-package",
        "--default-index",
        "--directory",
        "--env-file",
        "--exclude-newer",
        "--exclude-newer-package",
        "--extra",
        "--extra-index-url",
        "--find-links",
        "--fork-strategy",
        "--group",
        "--index",
        "--index-strategy",
        "--index-url",
        "--keyring-provider",
        "--link-mode",
        "--no-binary-package",
        "--no-build-isolation-package",
        "--no-build-package",
        "--no-editable-package",
        "--no-extra",
        "--no-group",
        "--no-sources-package",
        "--only-group",
        "--package",
        "--prerelease",
        "--prerelease-package",
        "--project",
        "--python",
        "--python-platform",
        "--refresh-package",
        "--reinstall-package",
        "--resolution",
        "--upgrade-group",
        "--upgrade-package",
        "--with",
        "--with-editable",
        "--with-requirements",
        "-C",
        "-P",
        "-f",
        "-i",
        "-p",
        "-w",
    }
)


_UV_RUN_OPTIONS_WITHOUT_VALUE: frozenset[str] = frozenset(
    {
        "--active",
        "--all-extras",
        "--all-groups",
        "--all-packages",
        "--compile-bytecode",
        "--exact",
        "--frozen",
        "--gui-script",
        "--isolated",
        "--locked",
        "--managed-python",
        "--module",
        "--no-binary",
        "--no-build",
        "--no-build-isolation",
        "--no-cache",
        "--no-config",
        "--no-default-groups",
        "--no-dev",
        "--no-editable",
        "--no-env-file",
        "--no-index",
        "--no-managed-python",
        "--no-progress",
        "--no-project",
        "--no-python-downloads",
        "--no-sources",
        "--no-sync",
        "--offline",
        "--only-dev",
        "--quiet",
        "--refresh",
        "--reinstall",
        "--script",
        "--system-certs",
        "--upgrade",
        "--verbose",
        "-U",
        "-m",
        "-n",
        "-q",
        "-s",
        "-v",
    }
)


def _uv_option_values(tokens: list[str], start: int, end: int, values: frozenset[str]) -> list[tuple[str, str | None]]:
    options: list[tuple[str, str | None]] = []
    index = start
    while index < end:
        word = tokens[index]
        if word == "--":
            break
        name, equal, value = word.partition("=")
        if name in values:
            if not equal:
                index += 1
                value = tokens[index]
            options.append((name, value))
        elif word.startswith("-") and not word.startswith("--"):
            for offset, letter in enumerate(word[1:], 2):
                option = "-" + letter
                if option in values:
                    attached = word[offset:]
                    if not attached:
                        index += 1
                    options.append((option, attached or tokens[index]))
                    break
                options.append((option, None))
        else:
            options.append((name, None))
        index += 1
    return options


def is_python_token(token: str) -> bool:
    return _PYTHON_TOKEN_PATTERN.match(token) is not None


def has_uv_terminal_option(tokens: Sequence[str]) -> bool:
    return any(token in _UV_TERMINAL_OPTIONS for token in tokens)


def resolve_uv_execution_index(tokens: list[str], uv_index: int) -> int | None:
    index, state = _scan_uv_options(tokens, uv_index + 1, _UV_GLOBAL_OPTIONS_WITH_VALUE, _UV_GLOBAL_OPTIONS_WITHOUT_VALUE)
    if state == "terminal":
        return uv_index
    if state != "reached":
        return None
    if tokens[index] != "run":
        return uv_index
    index, state = _scan_uv_options(tokens, index + 1, _UV_RUN_OPTIONS_WITH_VALUE, _UV_RUN_OPTIONS_WITHOUT_VALUE)
    if state == "terminal":
        return uv_index
    if state != "reached":
        return None
    return index


def is_agent_toolkit_script_invocation(tokens: Sequence[str], uv_index: int, execution_index: int) -> bool:
    index, state = _scan_uv_options(list(tokens), uv_index + 1, _UV_GLOBAL_OPTIONS_WITH_VALUE, _UV_GLOBAL_OPTIONS_WITHOUT_VALUE)
    if state != "reached" or index >= len(tokens) or tokens[index] != "run":
        return False
    run_index = index
    index, state = _scan_uv_options(list(tokens), run_index + 1, _UV_RUN_OPTIONS_WITH_VALUE, _UV_RUN_OPTIONS_WITHOUT_VALUE)
    if state != "reached" or index != execution_index:
        return False
    script_path = tokens[execution_index]
    normalized = script_path.replace("\\", "/")
    if any(option in tokens[run_index + 1 : execution_index] for option in ("--script", "-s")):
        return normalized.endswith(
            (
                "/agent-toolkit/scripts/atk_serve_plans_remote_helper.py",
                "/agent-toolkit/scripts/atk_serve_sessions_remote_helper.py",
            )
        )
    projects = [
        value
        for name, value in _uv_option_values(
            list(tokens), uv_index + 1, execution_index, _UV_GLOBAL_OPTIONS_WITH_VALUE | _UV_RUN_OPTIONS_WITH_VALUE
        )
        if name == "--project"
    ]
    project = projects[-1] if projects else None
    if project is None or not normalized.endswith(".py"):
        return False
    normalized_project = project.replace("\\", "/").rstrip("/")
    if not normalized.startswith(f"{normalized_project}/"):
        return False
    relative = normalized.removeprefix(f"{normalized_project}/")
    return relative.startswith("agent_toolkit/") or (relative.startswith("skills/") and "/scripts/" in relative)


def _scan_uv_options(
    tokens: list[str],
    start: int,
    with_value: frozenset[str],
    without_value: frozenset[str],
) -> tuple[int, Literal["terminal", "reached", "unresolved"]]:
    index = start
    while index < len(tokens):
        token = tokens[index]
        if has_uv_terminal_option((token,)):
            return index, "terminal"
        if token in with_value:
            index += 2
            continue
        name, separator, _ = token.partition("=")
        if separator and name in with_value:
            index += 1
            continue
        if token in without_value:
            index += 1
            continue
        if not token.startswith("-"):
            return index, "reached"
        return index, "unresolved"
    return index, "unresolved"
