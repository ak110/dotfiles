"""作業ツリーの`atk`を隔離した作業領域で実プロセスとして動かす。  pyfltr: allow-comment

実ユーザーのホーム・設定・状態・private-notes・依存環境から切り離す。

隔離の変数は試験の隔離（`agent_toolkit._testing.isolation`）と同じ定義（`agent_toolkit._common.isolated_environment`）から作り、
空の環境へ必要な変数だけを与えて起動する。LinuxとWindowsで動く。使い方と判定は`.claude/skills/verify/SKILL.md`にある。

    uv run --frozen python scripts/atk_sandbox.py setup <作業領域> <証拠の置き場所>
    uv run --frozen python scripts/atk_sandbox.py doctor <作業領域>
    uv run --frozen python scripts/atk_sandbox.py run <作業領域> <ラベル> <コマンド...>
    uv run --frozen python scripts/atk_sandbox.py cleanup <作業領域>
"""

import argparse
import io
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence

import psutil
from agent_toolkit._common import host_homes, isolated_environment, process_tree, storage_locations

from pytools._internal.common import find_dotfiles_root

_STATE_FILE = "sandbox.json"
_LABEL = re.compile(r"[A-Za-z0-9._-]+")
_PASSED_NAMES = (
    "LANG",
    "LC_ALL",
    "TERM",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
)

_HOME_PATHS = (
    ".claude",
    ".claude.json",
    ".claude/settings.json",
    ".claude/.credentials.json",
    ".local/bin/claude",
    ".local/share/claude/versions",
    ".codex",
    ".config",
    ".cache",
    ".local/share",
    ".local/state",
)


class SandboxError(Exception):
    pass


def _repository() -> pathlib.Path:
    root = find_dotfiles_root()
    if root is None:
        raise SandboxError("dotfilesの作業ツリーを特定できない")
    return root


def _atk_scripts(repository: pathlib.Path) -> pathlib.Path:
    return repository / "agent-toolkit" / "scripts"


def _require_absolute_directory(path: pathlib.Path, label: str) -> pathlib.Path:
    if not path.is_absolute() or not path.is_dir():
        raise SandboxError(f"{label}には既存のディレクトリの絶対パスを指定する: {path}")
    return pathlib.Path(os.path.realpath(path))


def _load(scratch: pathlib.Path) -> dict[str, str]:
    state = scratch / _STATE_FILE
    if not scratch.is_absolute() or not state.is_file():
        raise SandboxError(f"setupで作った作業領域の絶対パスを指定する: {scratch}")
    return json.loads(state.read_text(encoding="utf-8"))


def environment(scratch: pathlib.Path, state: Mapping[str, str]) -> dict[str, str]:
    """作業領域の中で`atk`を動かす環境を、空の環境から組み立てて返す。  pyfltr: allow-comment

    保存先の変数は作業領域の位置から毎回作り直し、記録した値は使わない。
    uvとmiseの取得物と信頼登録だけは実環境のものを使う。隔離すると依存とPythonを取得し直し、miseのshimが未信頼で止まる。
    """
    scratch = pathlib.Path(os.path.realpath(scratch))
    home = scratch / "home"
    variables = {name: value for name in _PASSED_NAMES if (value := os.environ.get(name)) is not None}
    variables.update(isolated_environment.directory_variables(scratch))
    variables.update(
        {
            "PATH": os.pathsep.join((state["atk_scripts"], os.environ.get("PATH", ""))),
            host_homes.CLAUDE_CONFIG_DIR_ENV: str(home / ".claude"),
            host_homes.CODEX_HOME_ENV: str(home / ".codex"),
            "TMPDIR": str(scratch / "tmp"),
            "TEMP": str(scratch / "tmp"),
            "TMP": str(scratch / "tmp"),
            "GIT_CONFIG_GLOBAL": str(scratch / "gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "UV_CACHE_DIR": state["uv_cache_dir"],
            "UV_PYTHON_INSTALL_DIR": state["uv_python_dir"],
            **{name: state[name] for name in ("MISE_CONFIG_DIR", "MISE_DATA_DIR", "MISE_STATE_DIR", "MISE_CACHE_DIR")},
        }
    )
    return variables


def _check_layout(scratch: pathlib.Path, variables: Mapping[str, str]) -> None:
    root = pathlib.Path(os.path.realpath(scratch))
    home = root / "home"
    for relative in _HOME_PATHS:
        resolved = pathlib.Path(os.path.realpath(home / relative))
        if not resolved.is_relative_to(home):
            raise SandboxError(f"検証領域の外を指す保存先: {home / relative} -> {resolved}")
    for name in (*isolated_environment.HOME_ENVIRONMENT_NAMES, *isolated_environment.CONFIG_DIRECTORY_ENVIRONMENT_NAMES):
        if not pathlib.Path(variables[name]).is_relative_to(root):
            raise SandboxError(f"検証領域と一致しない環境変数: {name}")


def _host_directory(command: Sequence[str]) -> str:
    result = process_tree.run_with_timeout(
        list(command), capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=60
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise SandboxError(f"{' '.join(command)}の結果を得られない（終了{result.returncode}）: {result.stderr.strip()}")
    return result.stdout.strip()


def _mise_directories() -> dict[str, str]:
    config = storage_locations.user_directory("XDG_CONFIG_HOME", ".config")
    data = storage_locations.user_directory("XDG_DATA_HOME", ".local/share")
    state = storage_locations.user_directory("XDG_STATE_HOME", ".local/state")
    cache = storage_locations.user_directory("XDG_CACHE_HOME", ".cache")
    if sys.platform == "win32":
        local = storage_locations.local_app_data()
        config = data = state = cache = local
    return {
        "MISE_CONFIG_DIR": os.environ.get("MISE_CONFIG_DIR") or str(config / "mise"),
        "MISE_DATA_DIR": os.environ.get("MISE_DATA_DIR") or str(data / "mise"),
        "MISE_STATE_DIR": os.environ.get("MISE_STATE_DIR") or str(state / "mise"),
        "MISE_CACHE_DIR": os.environ.get("MISE_CACHE_DIR") or str(cache / "mise"),
    }


def _resolve(command: Sequence[str], variables: Mapping[str, str]) -> list[str]:
    executable = shutil.which(command[0], path=variables["PATH"]) if not os.path.isabs(command[0]) else command[0]
    if executable is None:
        raise SandboxError(f"コマンドが見つからない: {command[0]}")
    return [executable, *command[1:]]


def _record(scratch: pathlib.Path, state: Mapping[str, str], label: str, command: Sequence[str]) -> tuple[int, pathlib.Path]:
    if not command or not _LABEL.fullmatch(label):
        raise SandboxError("ラベルは英数字と`._-`で、続けてコマンドを指定する")
    variables = environment(scratch, state)
    _check_layout(scratch, variables)
    evidence = pathlib.Path(state["evidence"])
    prefix = evidence / f"{len(list(evidence.glob('*.rc'))) + 1:02d}-{label}"
    prefix.with_name(prefix.name + ".cmd").write_text(pathlib.Path(command[0]).name + "\n", encoding="utf-8")
    with (
        prefix.with_name(prefix.name + ".out").open("wb") as out,
        prefix.with_name(prefix.name + ".err").open("wb") as err,
    ):
        status = subprocess.run(
            _resolve(command, variables), cwd=scratch / "work", env=variables, stdout=out, stderr=err, check=False
        ).returncode
    prefix.with_name(prefix.name + ".rc").write_text(f"{status}\n", encoding="utf-8")
    print(f"== {prefix}（終了コード{status}）")
    return status, prefix


def remaining_processes(scratch: pathlib.Path) -> list[psutil.Process]:
    home = str(pathlib.Path(os.path.realpath(scratch)) / "home")
    names = isolated_environment.HOME_ENVIRONMENT_NAMES
    found: list[psutil.Process] = []
    for process in psutil.process_iter():
        try:
            values = process.environ()
        except psutil.Error, OSError:
            continue
        if any(values.get(name) == home for name in names):
            found.append(process)
    return found


def setup(scratch: pathlib.Path, evidence: pathlib.Path) -> int:
    if not scratch.is_absolute() or not scratch.is_dir() or any(scratch.iterdir()):
        raise SandboxError(f"作業領域には空のディレクトリの絶対パスを指定する: {scratch}")
    scratch = pathlib.Path(os.path.realpath(scratch))
    evidence = _require_absolute_directory(evidence, "証拠の置き場所")
    if evidence.is_relative_to(scratch):
        raise SandboxError("証拠の置き場所は、後始末が消す作業領域の外に置く")
    repository = _repository()
    scripts = _atk_scripts(repository)
    if not (scripts / ("atk.cmd" if sys.platform == "win32" else "atk")).is_file():
        raise SandboxError(f"検証対象のatkが無い: {scripts}")
    state = {
        "evidence": str(evidence),
        "repository": str(repository),
        "atk_scripts": str(scripts),
        "uv_cache_dir": _host_directory(("uv", "cache", "dir")),
        "uv_python_dir": _host_directory(("uv", "python", "dir")),
        **_mise_directories(),
    }
    (scratch / _STATE_FILE).write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    variables = environment(scratch, state)
    for path in (scratch / "work", scratch / "tmp", *(pathlib.Path(variables[name]) for name in _directory_names())):
        path.mkdir(parents=True, exist_ok=True)
    (evidence / "sandbox-environment.json").write_text(
        json.dumps({name: variables[name] for name in sorted(variables)}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    remote = scratch / "notes-remote.git"
    notes = pathlib.Path(variables[storage_locations.PRIVATE_NOTES_ENV])
    for label, command in (
        ("git-name", ["git", "config", "--global", "user.name", "verify"]),
        ("git-email", ["git", "config", "--global", "user.email", "verify@example.invalid"]),
        ("notes-remote", ["git", "init", "--quiet", "--bare", "--initial-branch=main", str(remote)]),
        ("notes-init", ["git", "init", "--quiet", "--initial-branch=main", str(notes)]),
        ("notes-origin", ["git", "-C", str(notes), "remote", "add", "origin", str(remote)]),
        ("notes-commit", ["git", "-C", str(notes), "commit", "--quiet", "--allow-empty", "-m", "init"]),
        ("notes-push", ["git", "-C", str(notes), "push", "--quiet", "--set-upstream", "origin", "main"]),
        ("prepare", ["atk", "info"]),
    ):
        status, prefix = _record(scratch, state, label, command)
        if status != 0:
            raise SandboxError(f"作業領域を準備できない。{prefix}.errを読む")
    print(f"成功: 作業領域を準備した: {scratch}（証拠: {evidence}）")
    return 0


def _directory_names() -> tuple[str, ...]:
    return (*isolated_environment.HOME_ENVIRONMENT_NAMES, *isolated_environment.CONFIG_DIRECTORY_ENVIRONMENT_NAMES)


def run(scratch: pathlib.Path, label: str, command: Sequence[str], *, show: bool = True) -> tuple[int, pathlib.Path]:
    state = _load(scratch)
    status, prefix = _record(scratch, state, label, command)
    if show:
        sys.stdout.write(prefix.with_name(prefix.name + ".out").read_text(encoding="utf-8", errors="replace"))
        err = prefix.with_name(prefix.name + ".err").read_text(encoding="utf-8", errors="replace")
        if err:
            print("-- 標準エラー")
            sys.stdout.write(err)
    if remaining := remaining_processes(scratch):
        print(
            f"注意: 前景コマンドの終了後も隔離HOMEで動くプロセスが残っている。停止は行わない: {scratch / 'home'}",
            file=sys.stderr,
        )
        for process in remaining:
            print(f"残存PID: {process.pid}", file=sys.stderr)
    return status, prefix


def doctor(scratch: pathlib.Path) -> int:
    state = _load(scratch)
    root = pathlib.Path(os.path.realpath(scratch))
    expectations = (
        ("doctor-info", ["atk", "info"], f"plugin root: {pathlib.Path(state['atk_scripts']).parent}"),
        ("doctor-private-notes", ["atk", "config", "get", "private_notes"], str(root / "private-notes")),
        (
            "doctor-origin",
            ["git", "-C", str(root / "private-notes"), "remote", "get-url", "origin"],
            str(root / "notes-remote.git"),
        ),
    )
    ok = True
    for label, command, expected in expectations:
        status, prefix = run(scratch, label, command)
        lines = prefix.with_name(prefix.name + ".out").read_text(encoding="utf-8", errors="replace").splitlines()
        if status != 0 or expected not in lines:
            print(f"不一致: {label}（期待する行: {expected}）", file=sys.stderr)
            ok = False
    if not ok:
        print("失敗: 状態確認が一致しない。操作に進まない", file=sys.stderr)
        return 1
    print("成功: 状態確認が一致した")
    return 0


def _remove_readonly(function: Callable[[str], object], path: str, error: BaseException) -> None:
    """Windowsで読み取り専用のファイル（Gitのオブジェクトなど）は属性を外して消し直す。  pyfltr: allow-comment"""
    if isinstance(error, FileNotFoundError):
        return
    if not isinstance(error, PermissionError):
        raise error
    os.chmod(path, stat.S_IWRITE)
    function(path)


def cleanup(scratch: pathlib.Path) -> int:
    state = _load(scratch)
    if remaining := remaining_processes(scratch):
        print("失敗: 作業領域の環境で動くプロセスが残っている。起動した時の識別子で止めてから再実行する", file=sys.stderr)
        for process in remaining:
            print(f"残存PID: {process.pid}", file=sys.stderr)
        return 1
    shutil.rmtree(scratch, onexc=_remove_readonly)
    if scratch.exists():
        print(f"失敗: 作業領域が残っている: {scratch}", file=sys.stderr)
        return 1
    evidence = pathlib.Path(state["evidence"])
    print(f"成功: 作業領域を消した: {scratch}")
    print(f"証拠: {evidence}（コマンド{len(list(evidence.glob('*.rc')))}件）")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="作業ツリーのatkを隔離した作業領域で実プロセスとして動かす。")
    commands = parser.add_subparsers(dest="command", required=True)
    setup_parser = commands.add_parser("setup", help="空の作業領域を準備する")
    setup_parser.add_argument("scratch", type=pathlib.Path)
    setup_parser.add_argument("evidence", type=pathlib.Path)
    doctor_parser = commands.add_parser("doctor", help="作業領域の`atk`が隔離した保存先を使うことを確かめる")
    doctor_parser.add_argument("scratch", type=pathlib.Path)
    run_parser = commands.add_parser("run", help="作業領域の環境でコマンドを実行し、出力を証拠へ残す")
    run_parser.add_argument("scratch", type=pathlib.Path)
    run_parser.add_argument("label")
    run_parser.add_argument("argv", nargs=argparse.REMAINDER)
    cleanup_parser = commands.add_parser("cleanup", help="残ったプロセスが無ければ作業領域を消す")
    cleanup_parser.add_argument("scratch", type=pathlib.Path)
    args = parser.parse_args(argv)
    try:
        match args.command:
            case "setup":
                return setup(args.scratch, args.evidence)
            case "doctor":
                return doctor(args.scratch)
            case "run":
                return run(args.scratch, args.label, args.argv)[0]
            case _:
                return cleanup(args.scratch)
    except SandboxError as error:
        print(f"失敗: {error}", file=sys.stderr)
        return 2
    finally:
        sys.stdout.flush()
        sys.stderr.flush()


if __name__ == "__main__":
    sys.exit(main())
