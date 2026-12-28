from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

_ROOT_VARIABLE = "${CLAUDE_PLUGIN_ROOT}"
_LAUNCHER = "/scripts/launch.py"
CLAUDE_HOOK_LAUNCHER = f'"{_ROOT_VARIABLE}{_LAUNCHER}"'
HOOK_GENERATION_ROOT = 'const generationRoot: string = "";'
_BOUND_GENERATION_ROOT = re.compile(r'^const generationRoot: string = (".+");$', re.MULTILINE)


def bind(generation: Path, runtime: Path) -> None:
    def bind_servers(configuration: Any) -> Any:
        configuration = _replace(configuration, _ROOT_VARIABLE, str(generation))
        server = json.loads((runtime / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["agents_server"]
        configuration["mcpServers"]["agents_server"] = _replace(server, _ROOT_VARIABLE, str(runtime))
        return configuration

    _rewrite_json(generation / ".mcp.json", bind_servers)
    _rewrite_json(
        generation / "hooks" / "hooks.json",
        lambda configuration: _replace(configuration, CLAUDE_HOOK_LAUNCHER, _quoted_launcher(generation)),
    )
    helper_path = generation / "hooks" / "plugin_launch.ts"
    if helper_path.is_file():
        helper = helper_path.read_text(encoding="utf-8")
        root = json.dumps(generation.as_posix())
        if HOOK_GENERATION_ROOT in helper:
            helper = helper.replace(HOOK_GENERATION_ROOT, f"const generationRoot: string = {root};", 1)
        else:
            helper = helper.replace("`${root}/", f"`${{{root}}}/")
            resume_path = generation / "hooks" / "usage_limit_resume.ts"
            if resume_path.is_file():
                resume = resume_path.read_text(encoding="utf-8")
                resume = resume.replace("usageLimitResumePrompt($.plugin.root)", f"usageLimitResumePrompt({root})")
                resume_path.write_text(resume, encoding="utf-8")
        helper_path.write_text(helper, encoding="utf-8")


def unbind(copy: Path) -> None:
    helper_path = copy / "hooks" / "plugin_launch.ts"
    if not helper_path.is_file():
        return
    helper = helper_path.read_text(encoding="utf-8")
    bound = _BOUND_GENERATION_ROOT.search(helper)
    if bound is None:
        return
    generation = Path(json.loads(bound[1]))

    def unbind_servers(configuration: Any) -> Any:
        configuration = _replace(configuration, str(generation), _ROOT_VARIABLE)
        server = configuration["mcpServers"]["agents_server"]
        for index, argument in enumerate(server["args"]):
            runtime = argument.removesuffix(_LAUNCHER)
            if Path(runtime).is_absolute():
                server["args"][index] = argument.replace(runtime, _ROOT_VARIABLE)
        return configuration

    _rewrite_json(copy / ".mcp.json", unbind_servers)
    _rewrite_json(
        copy / "hooks" / "hooks.json",
        lambda configuration: _replace(configuration, _quoted_launcher(generation), CLAUDE_HOOK_LAUNCHER),
    )
    helper_path.write_text(helper.replace(bound[0], HOOK_GENERATION_ROOT, 1), encoding="utf-8")


def _quoted_launcher(root: Path) -> str:
    return shlex.quote(root.as_posix() + _LAUNCHER)


def _rewrite_json(path: Path, change: Callable[[Any], Any]) -> None:
    if path.is_file():
        configuration = change(json.loads(path.read_text(encoding="utf-8")))
        path.write_text(json.dumps(configuration, ensure_ascii=False), encoding="utf-8")


def _replace(value: Any, old: str, new: str) -> Any:
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, dict):
        return {key: _replace(item, old, new) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace(item, old, new) for item in value]
    return value
