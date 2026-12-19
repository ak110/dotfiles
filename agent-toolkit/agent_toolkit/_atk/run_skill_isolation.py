from __future__ import annotations

import json
import os
import pathlib
import sys
import urllib.parse
from collections.abc import Mapping

from agent_toolkit._atk import run_skill_state
from agent_toolkit._common import (
    host_homes,
    mcp_environment,
    private_notes,
    service_distribution,
    state_paths,
    storage_locations,
)
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command, remote

_SERVICE_SCOPE = "run-skill-observation"
_XDG_DEFAULTS = {"XDG_CONFIG_HOME": ".config", "XDG_DATA_HOME": ".local/share", "XDG_CACHE_HOME": ".cache"}


def _git(path: pathlib.Path, *args: str, missing: tuple[int, ...] = ()) -> str:
    result = command.run(args, path, capture_output=True, text=True, recover_stale_lock=False)
    if result.returncode in missing:
        return ""
    if result.returncode != 0:
        raise ValueError("private-notesのGit設定を読み取れない")
    return result.stdout.rstrip("\n")


def _common_dir(path: pathlib.Path) -> pathlib.Path | None:
    if not path.is_dir():
        return None
    result = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", missing=(128,))
    return pathlib.Path(result).resolve() if result else None


def _remote_urls(path: pathlib.Path) -> list[str]:
    names = _git(path, "remote").splitlines()
    return [
        url
        for name in names
        for kind in ([], ["--push"])
        for url in _git(path, "remote", "get-url", *kind, "--all", name).splitlines()
    ]


def _local_remote(url: str, cwd: pathlib.Path) -> pathlib.Path | None:
    if url.startswith("file://"):
        parsed = urllib.parse.urlsplit(url)
        if parsed.netloc not in ("", "localhost"):
            return None
        url = urllib.parse.unquote(parsed.path)
    elif ":" in url and not pathlib.Path(url).drive:
        return None
    return (cwd / url).resolve()


def _remote_identity(url: str, cwd: pathlib.Path) -> pathlib.Path | str:
    if (path := _local_remote(url, cwd)) is not None:
        return _common_dir(path) or path
    try:
        return remote.normalize_remote_url(url)
    except ValueError:
        return url


def same_queue(first: pathlib.Path, second: pathlib.Path) -> bool:
    if first.resolve() == second.resolve():
        return True
    left, right = _common_dir(first), _common_dir(second)
    if left is None or right is None:
        return False
    if left == right:
        return True
    return bool(
        {left, *(_remote_identity(url, first) for url in _remote_urls(first))}
        & {right, *(_remote_identity(url, second) for url in _remote_urls(second))}
    )


def _inside(value: pathlib.Path, root: pathlib.Path) -> bool:
    real = value.resolve()
    return value.is_absolute() and real.is_relative_to(root) and real != root


def _check_layout(notes: pathlib.Path) -> None:
    root = notes.parent
    home = storage_locations.process_home()
    state = state_paths.state_dir()
    if (
        not all(
            _inside(path, root)
            for path in (
                home,
                home / ".claude.json",
                state,
                host_homes.claude_config_dir(),
                host_homes.codex_home(),
                state / "run-skill" / "runs",
                state / "services",
                state / "session-review",
                *(
                    pathlib.Path(storage_locations.environment_directory(key) or home / default)
                    for key, default in _XDG_DEFAULTS.items()
                ),
            )
        )
        or not pathlib.Path(storage_locations.environment_directory("XDG_STATE_HOME") or "").is_absolute()
    ):
        raise ValueError(Check.DATA.explain("HOME・ホスト設定・XDGの状態と設定を観測用キューと同じ試行領域に置く"))


def validate_queue(notes: pathlib.Path) -> None:
    root = notes.parent
    common = _common_dir(notes)
    top = _git(notes, "rev-parse", "--show-toplevel") if common is not None else None
    if not top or pathlib.Path(top).resolve() != notes or common is None or not _inside(common, root):
        raise ValueError(Check.DATA.explain("観測用のprivate-notesには試行領域内の既存Git作業ツリーを指定する"))
    names = set(_git(notes, "remote").splitlines())
    routes = _git(notes, "config", "--get-regexp", r"^(branch\..*\.(remote|pushremote)|remote\.pushdefault)$", missing=(1,))
    if any(line.partition(" ")[2] not in names | {"."} for line in routes.splitlines()):
        raise ValueError(Check.DATA.explain("観測用キューの同期先は登録したローカルremoteで指定する"))
    for url in set(_remote_urls(notes)):
        path = _local_remote(url, notes)
        if (
            path is None
            or not _inside(path, root)
            or not path.is_dir()
            or _git(path, "rev-parse", "--is-bare-repository", missing=(128,)) != "true"
            or (common := _common_dir(path)) is None
            or not _inside(common, root)
        ):
            raise ValueError(Check.DATA.explain("観測用キューのfetch先とpush先は試行領域内の裸のGitリポジトリに限る"))


def _login_home() -> pathlib.Path:
    import pwd  # noqa: PLC0415

    return pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def prepare(notes: pathlib.Path, *, resume: bool) -> None:
    if sys.platform != "linux":
        raise ValueError(Check.MISTAKE.explain("明示隔離はLinuxのClaude Code起動に限る"))
    login_home = _login_home()
    if login_home.is_relative_to(notes.parent):
        raise ValueError(Check.DATA.explain("観測用キューはログインホームを含まない試行領域に置く"))
    _check_layout(notes)
    validate_queue(notes)
    active = private_notes.default_private_notes()
    defaults = (
        private_notes.implicit_private_notes(),
        login_home / "private-notes",
        login_home / ".local/share/agent-toolkit/private-notes",
    )
    if any(same_queue(notes, path) for path in defaults) or (
        (not resume or active.resolve() != notes) and same_queue(notes, active)
    ):
        raise ValueError(Check.DATA.explain("観測用には通常のprivate-notesとは別のGitキューを指定する"))


def check_cwd(cwd: pathlib.Path, notes: pathlib.Path) -> None:
    if not cwd.resolve().is_relative_to(notes.parent):
        raise ValueError(Check.DATA.explain("実行cwdを観測用キューと同じ試行領域に置く"))


def child_environment(notes: pathlib.Path) -> dict[str, str]:
    return {private_notes.PRIVATE_NOTES_ENV: str(notes), service_distribution.SCOPE_ENV: _SERVICE_SCOPE}


def check_launch_environment(before: Mapping[str, str], after: Mapping[str, str]) -> None:
    for key in (
        "HOME",
        "XDG_STATE_HOME",
        *_XDG_DEFAULTS,
        host_homes.CLAUDE_CONFIG_DIR_ENV,
        host_homes.CODEX_HOME_ENV,
        private_notes.PRIVATE_NOTES_ENV,
        service_distribution.SCOPE_ENV,
        run_skill_state.RUN_ID_ENV,
        mcp_environment.SESSION_START_INPUT_ENV,
    ):
        if before.get(key) != after.get(key):
            raise ValueError(Check.DATA.explain(f"Claude Codeの接続設定が観測用の環境変数 {key} を変更している"))


def report_destination(notes: pathlib.Path) -> pathlib.Path:
    run_id = os.environ.get(run_skill_state.RUN_ID_ENV, "")
    try:
        startup = json.loads(os.environ.get(mcp_environment.SESSION_START_INPUT_ENV, "null"))
    except ValueError:
        startup = None
    startup_id = startup.get("run_id") if isinstance(startup, dict) else None
    if not (run_skill_state.is_isolated_id(run_id) or run_skill_state.is_isolated_id(startup_id)):
        return notes
    if run_id != startup_id:
        raise ValueError(Check.DATA.explain("観測用run-skillの起動入力と実行識別子が一致しない"))
    try:
        record = run_skill_state.load(run_id)
        child_input = run_skill_state.StartupInput.model_validate(startup)
    except (OSError, ValueError) as error:
        raise ValueError("観測用run-skillの実行記録または起動入力を読み取れない") from error
    expected = record.isolated_private_notes
    if (
        expected is None
        or record.input != child_input
        or notes.resolve() != expected
        or os.environ.get(private_notes.PRIVATE_NOTES_ENV) != str(expected)
        or os.environ.get(service_distribution.SCOPE_ENV) != _SERVICE_SCOPE
    ):
        raise ValueError(Check.DATA.explain("観測用run-skillの保存先または状態領域が起動時の指定と一致しない"))
    _check_layout(expected)
    validate_queue(expected)
    return expected
