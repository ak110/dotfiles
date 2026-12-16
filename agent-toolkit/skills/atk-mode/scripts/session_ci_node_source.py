"""JUnitが報告した試験名は、手元の同一コミットで宣言を確認できた場合だけ再利用する。"""

import ast
import functools
import hashlib
import os
import re
import subprocess
from pathlib import Path

from agent_toolkit._atk.serve import versions
from agent_toolkit._git import command, remote

_MODULE = re.compile(r"(?:[\w-]+/)*(?:test_\w+|\w+_test)\.py", re.ASCII)


@functools.lru_cache(maxsize=1)
def _dotfiles() -> Path | None:
    repo = versions.package_checkout() or versions.dotfiles_checkout(Path.home())
    if repo is None:
        return None
    origin = remote.origin_url(repo)
    return repo if origin and remote.normalize_remote_url(origin) == "github.com/ak110/dotfiles" else None


@functools.lru_cache(maxsize=128)
def _declarations(commit: str, module: str) -> dict[str, str]:
    if (repo := _dotfiles()) is None:
        return {}
    # 部分複製で足りないオブジェクトを取得せず、作業中のファイルや現在のHEADを代用しない。
    result = command.run(
        ["--no-replace-objects", "cat-file", "blob", f"{commit}:{module}"],
        cwd=repo,
        recover_stale_lock=False,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True,
        timeout=5,
    )
    if result.returncode or len(result.stdout) > 1024 * 1024:
        return {}
    tree = ast.parse(result.stdout.decode("utf-8-sig"))
    return {
        hashlib.sha256(item.name.encode()).hexdigest(): item.name
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_")
    }


def verified_node(commit: str, node: str, *, reading: bool) -> str | None:
    module, _, name = node.partition("::")
    if not _MODULE.fullmatch(module) or not re.fullmatch("[0-9a-f]{40}", commit):
        return None
    try:
        names = _declarations(commit, module)
    except OSError, ValueError, SyntaxError, RecursionError, subprocess.SubprocessError:
        return None
    if reading:
        return f"{module}::{names[name]}" if name in names else None
    digest = hashlib.sha256(name.encode()).hexdigest()
    return f"{module}::{digest}" if names.get(digest) == name else None
