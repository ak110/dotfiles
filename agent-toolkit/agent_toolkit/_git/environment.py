"""対象のリポジトリを指定したGitへ、呼び出し元のリポジトリの指定を渡さないための環境。  pyfltr: allow-comment

linked worktreeのhookなどで動くと、Gitが置いた`GIT_DIR`がcwdと`-C`より優先され、指定と違うリポジトリを操作する。
2026-12-23、commit hookから動いたprivate-notesの同期が、公開リポジトリへ`git push`した。
"""

import contextlib
import contextvars
import os
import pathlib
import re
import shlex
from collections.abc import Generator

LOCAL_NAMES = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_NAMESPACE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)
"""`git rev-parse --local-env-vars`が示す名前と、refの置き場所を変える`GIT_NAMESPACE`。  pyfltr: allow-comment"""

REPOSITORY_NAMES = LOCAL_NAMES - {"GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"}
"""設定の値を運ぶ2つを除いた、呼び出し元のリポジトリだけに当てはまる名前。  pyfltr: allow-comment"""

_INDEX: contextvars.ContextVar[str | None] = contextvars.ContextVar("git_index", default=None)
_PARAMETER = re.compile(r"(?:'[^']*'|\\.|[^\s'\\])+", re.DOTALL)
_REPOSITORY_SETTING = re.compile(r"(?:remote|branch)\.|core\.(?:worktree|bare)(?:=|\Z)", re.IGNORECASE)


@contextlib.contextmanager
def index_scope(path: str | pathlib.Path | None) -> Generator[None]:
    """この文脈で対象のリポジトリを指定したGitに、意図して選んだindexを使わせる。`None`なら変えない。  pyfltr: allow-comment"""
    token = _INDEX.set(_INDEX.get() if path is None else str(path))
    try:
        yield
    finally:
        _INDEX.reset(token)


def repository_environment(**overrides: str) -> dict[str, str]:
    """今の環境から呼び出し元のリポジトリの指定を外し、`overrides`を足した環境を返す。

    `git -c`と`GIT_CONFIG_COUNT`の設定は、会話のhookの所在や`safe.directory`を運ぶため、
    送り先・追跡先・作業ツリーを変えるものだけを外す。  pyfltr: allow-comment
    """
    environment = {name: value for name, value in os.environ.items() if name not in REPOSITORY_NAMES}
    _drop_parameters(environment)
    _drop_counted(environment)
    if (index := _INDEX.get()) is not None:
        environment["GIT_INDEX_FILE"] = index
    return environment | overrides


def _drop_parameters(environment: dict[str, str]) -> None:
    entries = _PARAMETER.findall(environment.get("GIT_CONFIG_PARAMETERS", ""))
    kept = [entry for entry in entries if not _REPOSITORY_SETTING.match("".join(shlex.split(entry)))]
    if len(kept) == len(entries):
        return
    del environment["GIT_CONFIG_PARAMETERS"]
    if kept:
        environment["GIT_CONFIG_PARAMETERS"] = " ".join(kept)


def _drop_counted(environment: dict[str, str]) -> None:
    count = environment.get("GIT_CONFIG_COUNT", "")
    if not count.isdecimal():
        return
    names = [(f"GIT_CONFIG_KEY_{index}", f"GIT_CONFIG_VALUE_{index}") for index in range(int(count))]
    kept = [pair for pair in names if not _REPOSITORY_SETTING.match(environment.get(pair[0], ""))]
    if len(kept) == len(names):
        return
    values = [tuple(environment.get(name) for name in pair) for pair in kept]
    for name in (name for pair in names for name in pair):
        environment.pop(name, None)
    environment["GIT_CONFIG_COUNT"] = str(len(kept))
    for pair, settings in zip(names, values, strict=False):
        environment.update({name: value for name, value in zip(pair, settings, strict=True) if value is not None})
