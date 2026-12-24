"""セッションで使うGit hookの固定配置とコマンドスコープの設定。pyfltr: allow-comment"""

import os
import pathlib
import re
import shlex
import shutil
import stat
from collections.abc import Mapping, Sequence

from agent_toolkit._common import atomic_file, delegated_session, host_homes, native_launch, storage_locations

HOOKS_ENV = "AGENT_TOOLKIT_COMMIT_HOOKS"
_CLAUDE_ROOT_ENV = "AGENT_TOOLKIT_COMMIT_CLAUDE_ROOT"
_CLAUDE_UV_ENV = "AGENT_TOOLKIT_COMMIT_CLAUDE_UV"
_CLAUDE_CACHE_ENV = "AGENT_TOOLKIT_COMMIT_CLAUDE_LAUNCH_CACHE"
_CLAUDE_NATIVE_ENV = "AGENT_TOOLKIT_COMMIT_CLAUDE_NATIVE"
_CLAUDE_PYTHON_ENV = "AGENT_TOOLKIT_COMMIT_CLAUDE_PYTHON"
_CLAUDE_PREPARED_ENV = "AGENT_TOOLKIT_COMMIT_CLAUDE_PREPARED_PYTHON"

CLAUDE_EXPORTS = (
    HOOKS_ENV,
    _CLAUDE_ROOT_ENV,
    _CLAUDE_UV_ENV,
    _CLAUDE_CACHE_ENV,
    _CLAUDE_NATIVE_ENV,
    _CLAUDE_PREPARED_ENV,
    _CLAUDE_PYTHON_ENV,
)

_LAUNCHER = "scripts/launch.py"
_TARGET = "agent_toolkit/_hooks/git_commit_msg.py"
_LEGACY_CACHE = ".launch-uv-cache"
_CLAUDE_CACHE_REFERENCE = f"${{{_CLAUDE_CACHE_ENV}:-${{{_CLAUDE_ROOT_ENV}:?}}/{_LEGACY_CACHE}}}"
_UV_ARGUMENTS = ("--no-config", "--no-project", "--python", "3.15", "python")


_HOOKS = (
    "applypatch-msg",
    "pre-applypatch",
    "post-applypatch",
    "pre-commit",
    "pre-merge-commit",
    "prepare-commit-msg",
    "commit-msg",
    "post-commit",
    "pre-rebase",
    "post-checkout",
    "post-merge",
    "pre-push",
    "pre-receive",
    "update",
    "proc-receive",
    "post-receive",
    "post-update",
    "reference-transaction",
    "push-to-checkout",
    "pre-auto-gc",
    "post-rewrite",
    "sendemail-validate",
    "fsmonitor-watchman",
    "p4-changelist",
    "p4-prepare-changelist",
    "p4-post-changelist",
    "p4-pre-submit",
    "post-index-change",
)


def claude_directory(home: pathlib.Path) -> pathlib.Path:
    return host_homes.commit_hook_directory(home, "claude") / "session"


def commit_hook_installed(*, is_codex: bool) -> bool:
    home = storage_locations.home_in(os.environ)
    if is_codex:
        return (host_homes.commit_hook_directory(home, "codex") / "commit-msg").is_file()
    # プラグイン再読込だけでは、既存BashのSessionStart設定は置き換わらない。  # pyfltr: allow-comment
    return any(
        (directory / "commit-msg").is_file()
        for directory in (claude_directory(home), host_homes.commit_hook_directory(home, "claude"))
    )


def config_parameter(directory: pathlib.PurePath) -> str:
    value = directory.as_posix().replace("'", "'\\''").replace("!", "'\\!'")
    return "'core.hooksPath'='" + value + "'"


def original_environment(directory: pathlib.Path, environment: Mapping[str, str]) -> dict[str, str]:
    original = dict(environment)
    key = "GIT_CONFIG_PARAMETERS"
    directories = [directory]
    home = storage_locations.home_in(os.environ)
    if directory == claude_directory(home):
        # 入れ子の会話が継承した旧Claude・Codexのラッパーを再実行せず、既存hookへ転送する。  # pyfltr: allow-comment
        directories.extend(host_homes.commit_hook_directory(home, host) for host in ("claude", "codex"))
    restored = original.get(key, "")
    for installed in directories:
        pattern = r"(?<!\S)" + re.escape(config_parameter(installed)) + r"(?!\S)"
        restored = re.sub(pattern, "", restored).strip()
    if restored:
        original[key] = restored
    else:
        original.pop(key, None)
    for name in (
        HOOKS_ENV,
        _CLAUDE_ROOT_ENV,
        _CLAUDE_UV_ENV,
        _CLAUDE_CACHE_ENV,
        _CLAUDE_NATIVE_ENV,
        _CLAUDE_PYTHON_ENV,
        _CLAUDE_PREPARED_ENV,
    ):
        original.pop(name, None)
    return original


def without_unrunnable_session_hooks(environment: Mapping[str, str]) -> dict[str, str]:
    """Claudeのセッションのhookを実行できる変数が欠けた環境から、そのhookの場所も外す。

    環境を選別する処理が`AGENT_TOOLKIT_COMMIT_CLAUDE_*`だけを外して`GIT_CONFIG_PARAMETERS`を残すと、
    子のGitがhookの起動で失敗し、private-notesの同期などのref更新が止まる。
    pyfltr: allow-comment
    """
    result = dict(environment)
    if result.get(_CLAUDE_ROOT_ENV) and (result.get(_CLAUDE_UV_ENV) or result.get(_CLAUDE_NATIVE_ENV)):
        return result
    parameters = result.get("GIT_CONFIG_PARAMETERS", "")
    pattern = r"(?<!\S)" + re.escape(config_parameter(claude_directory(storage_locations.process_home()))) + r"(?!\S)"
    restored = " ".join(re.sub(pattern, "", parameters).split())
    if restored == parameters:
        return result
    if restored:
        result["GIT_CONFIG_PARAMETERS"] = restored
    else:
        result.pop("GIT_CONFIG_PARAMETERS", None)
    return result


def atk_environment(arguments: Sequence[str], environment: dict[str, str]) -> dict[str, str]:
    directory = environment.get(HOOKS_ENV)
    if directory and tuple(arguments[:2]) != ("run-script", "commit-with-timeout"):
        return original_environment(pathlib.Path(directory), environment)
    return without_unrunnable_session_hooks(environment)


def install_claude(
    directory: pathlib.Path,
    root: pathlib.Path,
    *,
    base_python: pathlib.Path | None = None,
    prepared: pathlib.Path | None = None,
) -> str:
    _validate_installation(directory, root)
    launcher = native_launch.native_launcher()
    uv = _uv_path()
    python = base_python.as_posix() if base_python is not None else ""
    _install(directory, _claude_runner(directory), claude=True)
    return claude_exports(
        {
            HOOKS_ENV: directory.as_posix(),
            _CLAUDE_ROOT_ENV: root.as_posix(),
            _CLAUDE_UV_ENV: uv.as_posix(),
            _CLAUDE_CACHE_ENV: native_launch.launch_uv_cache().as_posix(),
            _CLAUDE_NATIVE_ENV: launcher.as_posix() if launcher else "",
            _CLAUDE_PREPARED_ENV: prepared.as_posix() if prepared else "",
            _CLAUDE_PYTHON_ENV: python,
        }
    )


def claude_exports(values: Mapping[str, str]) -> str:
    """Bashツールの前置きへ入る変数とhookの配置の設定。試行worktreeの回収もこの形で照合する。  pyfltr: allow-comment"""
    setting = shlex.quote(config_parameter(pathlib.PurePosixPath(values[HOOKS_ENV])))
    return (
        "".join(f"export {name}={shlex.quote(values[name])}\n" for name in CLAUDE_EXPORTS)
        + 'case " ${GIT_CONFIG_PARAMETERS-}" in\n'
        + f'  *" "{setting}) ;;\n'
        + f'  *) export GIT_CONFIG_PARAMETERS="${{GIT_CONFIG_PARAMETERS:+$GIT_CONFIG_PARAMETERS }}"{setting} ;;\n'
        + "esac\n"
    )


def _claude_runner(directory: pathlib.Path) -> str:
    root = f"${{{_CLAUDE_ROOT_ENV}:?}}"
    # 配布の更新後も、共用hookを読む既存セッションには新しい変数がない。  # pyfltr: allow-comment
    return (
        f'"${{{_CLAUDE_UV_ENV}:?}}" run --cache-dir "{_CLAUDE_CACHE_REFERENCE}" {shlex.join(_UV_ARGUMENTS)} '
        f'"{root}/{_LAUNCHER}" "{root}/{_TARGET}" {shlex.quote(directory.as_posix())}'
    )


def install(directory: pathlib.Path, root: pathlib.Path) -> bool:
    _validate_installation(directory, root)
    if (launcher := native_launch.native_launcher()) is not None:
        return _install(directory, shlex.join([launcher.as_posix(), root.as_posix(), _TARGET, directory.as_posix()]))
    runner = shlex.join(
        [
            _uv_path().as_posix(),
            "run",
            "--cache-dir",
            native_launch.launch_uv_cache().as_posix(),
            *_UV_ARGUMENTS,
            (root / _LAUNCHER).as_posix(),
            (root / _TARGET).as_posix(),
            directory.as_posix(),
        ]
    )
    return _install(directory, runner)


def _validate_installation(directory: pathlib.Path, root: pathlib.Path) -> None:
    if not directory.is_absolute() or not root.is_absolute():
        raise ValueError("Git hookの固定配置と配布先は絶対パスで指定する")
    if not (root / _LAUNCHER).is_file() or not (root / _TARGET).is_file():
        raise FileNotFoundError(f"Git hookの配布先が揃っていない: {root}")


def _uv_path() -> pathlib.Path:
    if uv := shutil.which("uv"):
        return pathlib.Path(uv).absolute()
    raise FileNotFoundError("Git hookの起動に必要なuvが見つからない")


# commit本文と公開前の検査にPythonが要るフック名。  # pyfltr: allow-comment
_CHECKED_HOOKS = frozenset({"commit-msg", "pre-push"})


def _forward_only_exit(name: str, directory: pathlib.Path) -> str:
    """転送先の既存hookがないと確かめられたときだけ、Pythonを起動せずに終えるシェル文を返す。

    Gitが試験の一時リポジトリの操作ごとに全フック名を起動するため、起動費用の大半を占める転送だけの起動を除く。
    `core.hooksPath`が自分以外から設定されている時と、判定に失敗したときはPythonへ任せて転送の解決を同じにする。
    `git init`の途中に起動されたときは`git rev-parse`が失敗するため、Gitが渡す作成中の`GIT_DIR`を共通Gitディレクトリとする。
    pyfltr: allow-comment
    """
    if name in _CHECKED_HOOKS:
        return ""
    own = shlex.quote(f"command\t{directory.as_posix()}")
    return (
        f"if {{ values=$(git config --show-scope --get-all core.hooksPath 2>/dev/null) || [ $? -eq 1 ]; }}; then\n"
        f"    if [ -z \"$(printf '%s\\n' \"$values\" | grep -v -x -F -e {own} -e '')\" ] &&\n"
        "        common=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null ||\n"
        '            { [ -n "${GIT_DIR-}" ] && printf \'%s\\n\' "$GIT_DIR"; }) &&\n'
        f'        [ ! -e "$common/hooks/{name}" ]; then\n'
        "        exit 0\n"
        "    fi\n"
        "fi\n"
    )


def _select_claude_root() -> str:
    root = f"${{{_CLAUDE_ROOT_ENV}:?}}"
    delegated = f"${{{delegated_session.PLUGIN_ROOT_ENV}:-}}"
    return (
        f'if [ ! -f "{root}/{_LAUNCHER}" ] || [ ! -f "{root}/{_TARGET}" ]; then\n'
        f'    if [ -n "{delegated}" ] && [ -f "{delegated}/{_LAUNCHER}" ] && [ -f "{delegated}/{_TARGET}" ]; then\n'
        f'        export {_CLAUDE_ROOT_ENV}="{delegated}"\n'
        "    fi\n"
        "fi\n"
    )


def _hook_source(
    name: str,
    runner: str,
    *,
    session_directory: pathlib.Path | None = None,
    direct_python: bool = True,
    hooks_directory: pathlib.Path | None = None,
) -> str:
    arguments = f'{name} "$original_cwd" "$@"'
    fast = "" if hooks_directory is None else _forward_only_exit(name, hooks_directory)
    native = ""
    if session_directory is not None:
        launcher = f"${{{_CLAUDE_NATIVE_ENV}:-}}"
        root = f"${{{_CLAUDE_ROOT_ENV}:?}}"
        paths = shlex.join([_TARGET, session_directory.as_posix()])
        native = _select_claude_root()
        native += f'if [ -x "{launcher}" ]; then\n    exec "{launcher}" "{root}" {paths} {arguments}\nfi\n'
        if direct_python:
            python = f"${{{_CLAUDE_PYTHON_ENV}:-}}"
            uv = f"${{{_CLAUDE_UV_ENV}:-}}"
            prepared_path = f"${{{_CLAUDE_PREPARED_ENV}:-}}"
            native += (
                f'if [ -n "{uv}" ] && [ -x "{prepared_path}" ]; then\n'
                f'    exec "{prepared_path}" -S "{root}/{_LAUNCHER}" "{root}/{_TARGET}" '
                f"{shlex.quote(session_directory.as_posix())} {arguments}\nfi\n"
                f'if [ -n "{uv}" ] && [ -x "{python}" ]; then\n'
                f'    exec "{python}" -S "{root}/{_LAUNCHER}" "{root}/{_TARGET}" '
                f"{shlex.quote(session_directory.as_posix())} {arguments}\nfi\n"
            )
    return f"#!/bin/sh\noriginal_cwd=$PWD\n{fast}cd / || exit 1\n{native}exec {runner} {arguments}\n"


def is_forwarder(name: str, directory: pathlib.Path, source: str) -> bool:
    claude = _claude_runner(directory)
    for direct in (True, False):
        current = _hook_source(name, claude, session_directory=directory, direct_python=direct, hooks_directory=directory)
        if source in (current, current.replace(_select_claude_root(), "", 1)):
            return True
    if any(
        source == _hook_source(name, claude.replace(_CLAUDE_CACHE_REFERENCE, old_cache, 1))
        for old_cache in (f"${{{_CLAUDE_CACHE_ENV}:?}}", f"${{{_CLAUDE_ROOT_ENV}:?}}/{_LEGACY_CACHE}")
    ):
        return True
    runner = source.removeprefix(_hook_source(name, "", hooks_directory=directory).partition("exec ")[0] + "exec ")
    runner = runner.removesuffix(f' {name} "$original_cwd" "$@"\n')
    try:
        argv = shlex.split(runner)
    except ValueError:
        return False
    if len(argv) == 4:
        launcher, root_arg, target, hooks = argv
        return (
            pathlib.Path(launcher).name in {"atk-launcher", "atk-launcher.exe"}
            and pathlib.Path(launcher).is_absolute()
            and pathlib.Path(root_arg).is_absolute()
            and target == _TARGET
            and pathlib.Path(hooks) == directory
            and source == _hook_source(name, shlex.join(argv), hooks_directory=directory)
        )
    if len(argv) < 7:
        return False
    uv, run, cache_option, *arguments, launcher, target, hooks = argv
    root = pathlib.Path(launcher).parent.parent
    if cache_option != "--cache-dir" or not arguments:
        return False
    cache, *arguments = arguments
    return (
        pathlib.Path(uv).name in {"uv", "uv.exe"}
        and pathlib.Path(uv).is_absolute()
        and run == "run"
        and _forwarder_cache(pathlib.Path(cache), root)
        and tuple(arguments) == _UV_ARGUMENTS
        and pathlib.Path(launcher) == root / _LAUNCHER
        and pathlib.Path(target) == root / _TARGET
        and pathlib.Path(hooks) == directory
        and source
        == _hook_source(
            name, shlex.join([uv, run, cache_option, cache, *arguments, launcher, target, hooks]), hooks_directory=directory
        )
    )


def _forwarder_cache(cache: pathlib.Path, root: pathlib.Path) -> bool:
    return cache == root / _LEGACY_CACHE or (
        cache.is_absolute()
        and (
            cache.parts[-2:] == ("agent-toolkit", "launch-uv-cache")
            or cache.parts[-3:] == ("agent-toolkit", "Cache", "launch-uv-cache")
        )
    )


def _install(directory: pathlib.Path, runner: str, *, claude: bool = False) -> bool:
    changed = False
    for name in _HOOKS:
        path = directory / name
        source = _hook_source(name, runner, session_directory=directory if claude else None, hooks_directory=directory)
        if not path.is_file() or path.read_text(encoding="utf-8") != source:
            atomic_file.atomic_write(path, source)
            changed = True
        if not os.access(path, os.X_OK):
            path.chmod(0o755)
    return changed


def merge_codex_config(path: pathlib.Path, directory: pathlib.Path | None) -> bool:
    import tomlkit  # noqa: PLC0415

    # ユーザーが手で編集する設定のため、リンク・権限・BOMを保って書き換える。  # pyfltr: allow-comment
    path = path.resolve() if path.is_symlink() else path
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    try:
        source = path.read_text(encoding="utf-8") if mode is not None else ""
        original = source.removeprefix("\ufeff")
        document = tomlkit.parse(original)
    except ValueError as error:
        raise ValueError(f"{path} を読めません: {error}。このファイルをUTF-8のTOMLに直して、同じ操作を再実行する") from error

    def save() -> bool:
        atomic_file.atomic_write(path, source.removesuffix(original) + tomlkit.dumps(document))
        if mode is not None:
            path.chmod(mode)
        return True

    policy = document.setdefault("shell_environment_policy", {})
    settings = policy.setdefault("set", {})
    previous = settings.get("GIT_CONFIG_PARAMETERS", "")
    old = settings.get(HOOKS_ENV)
    if old:
        old_parameter = config_parameter(pathlib.Path(old))
        if previous.endswith(old_parameter):
            previous = previous.removesuffix(old_parameter).rstrip()
    if directory is None:
        if not old:
            return False
        del settings[HOOKS_ENV]
        if previous:
            settings["GIT_CONFIG_PARAMETERS"] = previous
        else:
            settings.pop("GIT_CONFIG_PARAMETERS", None)
        return save()
    settings[HOOKS_ENV] = directory.as_posix()
    settings["GIT_CONFIG_PARAMETERS"] = (previous + " " + config_parameter(directory)).strip()
    if includes := policy.get("include_only"):
        for name in (HOOKS_ENV, "GIT_CONFIG_PARAMETERS"):
            if name not in includes:
                includes.append(name)
    if (filters := policy.get("filters")) and "include" in filters.values():
        for name in (HOOKS_ENV, "GIT_CONFIG_PARAMETERS"):
            filters.setdefault(name, "include")
    return original != tomlkit.dumps(document) and save()


def is_executable_hook(path: pathlib.Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode) and os.access(path, os.X_OK)
    except FileNotFoundError, NotADirectoryError:
        return False
