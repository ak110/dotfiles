from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Mapping, MutableMapping, Sequence

from agent_toolkit._agents_server import direct_launch_quota
from agent_toolkit._common import (
    delegated_session,
    host_homes,
    mcp_environment,
    private_directory,
    runtime_environment,
    session_activity,
    state_paths,
    storage_locations,
    subject_run,
    subject_sandbox,
    subject_write_guard,
)
from agent_toolkit._common.inherited_venv import strip_inherited_venv

EVIDENCE_NAME = "launch-evidence.jsonl"
EXIT_REFUSED = 3
_PRINT_OPTIONS = frozenset({"-p", "--print"})
_XDG_DEFAULTS = {"XDG_CONFIG_HOME": ".config", "XDG_DATA_HOME": ".local/share", "XDG_CACHE_HOME": ".cache"}
_LOCATION_KEYS = ("HOME", host_homes.CLAUDE_CONFIG_DIR_ENV, "XDG_STATE_HOME", *_XDG_DEFAULTS)
_HOOK_MODE_KEYS = ("CLAUDE_CODE_SAFE_MODE", "CLAUDE_CODE_SIMPLE")
_INLINE_SETTINGS = "<--settingsのインラインJSON。値は記録しない>"
_NEXT_STEP = (
    "次の操作: 指摘されたパス・引数・設定を直し、同じ起動口で再照合する。"
    "隔離したまま認証できない時は、通常の環境で直接起動せず、実応答を未確認として残す。"
)


def _inline_settings(command: Sequence[str]) -> set[int]:
    indexes: set[int] = set()
    for index, value in enumerate(command):
        if value.startswith("--settings=") and value.removeprefix("--settings=").lstrip().startswith("{"):
            indexes.add(index)
        elif value == "--settings" and index + 1 < len(command) and command[index + 1].lstrip().startswith("{"):
            indexes.add(index + 1)
    return indexes


def recorded_argv(command: Sequence[str]) -> list[str]:
    inline = _inline_settings(command)
    return [
        ("--settings=" + _INLINE_SETTINGS if value.startswith("--settings=") else _INLINE_SETTINGS)
        if index in inline
        else value
        for index, value in enumerate(command)
    ]


def _settings_sources(command: Sequence[str], environ: Mapping[str, str], cwd: pathlib.Path) -> list[tuple[str, str]]:
    sources: list[tuple[str, str]] = []
    for index, value in enumerate(command):
        inline = value.removeprefix("--settings=") if value.startswith("--settings=") else None
        if value == "--settings" and index + 1 < len(command):
            inline = command[index + 1]
        if inline is None:
            continue
        if inline.lstrip().startswith("{"):
            sources.append(("--settings", inline))
        else:
            path = (cwd / inline).resolve()
            sources.append((f"--settings {path}", path.read_text(encoding="utf-8")))
    home = pathlib.Path(storage_locations.environment_directory("HOME", environ) or "")
    config = host_homes.claude_config_dir(environ, home=home)
    managed = pathlib.Path("/etc/claude-code/managed-settings.json")
    for path in (managed, config / "settings.json", cwd / ".claude" / "settings.json", cwd / ".claude" / "settings.local.json"):
        if path.is_file():
            sources.append((str(path), path.read_text(encoding="utf-8")))
    return sources


def _plugin_dirs(command: Sequence[str], cwd: pathlib.Path) -> list[pathlib.Path]:
    dirs: list[pathlib.Path] = []
    for index, value in enumerate(command):
        if value == "--plugin-dir" and index + 1 < len(command):
            dirs.append(cwd / command[index + 1])
        elif value.startswith("--plugin-dir="):
            dirs.append(cwd / value.removeprefix("--plugin-dir="))
    return dirs


def _locations(environ: Mapping[str, str], cwd: pathlib.Path) -> dict[str, pathlib.Path]:
    home = storage_locations.environment_directory("HOME", environ) or ""
    if not home or not pathlib.Path(home).is_absolute():
        raise ValueError("HOMEが絶対パスでない")
    home_path = pathlib.Path(home)
    with runtime_environment.bind(runtime_environment.CallerContext(environment=dict(environ), cwd=cwd)):
        state = state_paths.state_dir(os_name="posix")
    config = host_homes.claude_config_dir(environ, home=home_path)
    project = re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    return {
        "HOME": home_path,
        "~/.claude.json": home_path / ".claude.json",
        "CLAUDE_CONFIG_DIR": config,
        "CLAUDE_CONFIG_DIR/.claude.json": config / ".claude.json",
        "CLAUDE_CONFIG_DIR/projects": config / "projects",
        "CLAUDE_CONFIG_DIR/projects/<cwd>": config / "projects" / project,
        **{key: pathlib.Path(environ.get(key) or home_path / default) for key, default in _XDG_DEFAULTS.items()},
        "agent-toolkit state": state,
        "session-review pending": state / "session-review" / "pending",
        "cwd": cwd,
    }


def check(
    environ: Mapping[str, str], cwd: pathlib.Path, area: pathlib.Path, command: Sequence[str]
) -> tuple[list[dict[str, object]], list[str]]:
    root = area.resolve()
    rows: list[dict[str, object]] = []
    problems: list[str] = []
    import pwd  # noqa: PLC0415

    login_home = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    if login_home.is_relative_to(root):
        problems.append(f"評価領域がログインホームを含む: {login_home}")

    def judge(label: str, environment: Mapping[str, str]) -> None:
        try:
            locations = _locations(environment, cwd)
        except ValueError as error:
            problems.append(f"{label}: 保存先を解決できない（{error}）")
            return
        for name, path in [*locations.items(), *((f"--plugin-dir {p}", p) for p in _plugin_dirs(command, cwd))]:
            resolved = path.resolve()
            inside = path.is_absolute() and resolved.is_relative_to(root)
            rows.append({"source": label, "name": name, "path": str(path), "resolved": str(resolved), "inside": inside})
            if not inside:
                problems.append(f"{label}: {name} が評価領域の外を指す（{resolved}）")

    if cwd.resolve() == root:
        problems.append("--cwdには専用ホームや起動証拠を含む評価領域そのものではなく、その下の作業ディレクトリを指定する")
    for index, argument in enumerate(command):
        option, equals, value = argument.partition("=")
        if option in {"--bare", "--safe-mode"}:
            problems.append(f"{option}は書き込みを制限するフックを読まないため受け付けない")
        elif option == "--setting-sources":
            if not equals and index + 1 < len(command):
                value = command[index + 1]
            if "user" not in value.split(","):
                problems.append("書き込みを制限するフックを読むため、--setting-sourcesにuserを含める")
    judge("環境", environ)
    try:
        sources = _settings_sources(command, environ, cwd)
    except OSError as error:
        problems.append(f"設定ファイルを読めない（{error}）")
        sources = []
    for name, text in sources:
        try:
            settings = json.loads(text)
        except ValueError:
            problems.append(f"{name}: 設定をJSONとして読めず、envによる保存先の上書きを確かめられない")
            continue
        if isinstance(settings, dict) and settings.get("disableAllHooks"):
            problems.append(f"{name}: disableAllHooksが作業領域の外への書込を止めるフックを無効にするため受け付けない")
        overrides = settings.get("env") if isinstance(settings, dict) else None
        if not isinstance(overrides, dict):
            continue
        problems.extend(
            f"{name}: フックを無効にする環境変数 {key} をenvから外す" for key in _HOOK_MODE_KEYS if key in overrides
        )
        problems.extend(
            f"{name}: envが保存先の環境変数 {key} を上書きする。照会先が照合した保存先とずれるため受け付けない"
            for key in overrides
            if key in _LOCATION_KEYS
        )
    return rows, problems


def isolated_environment(environ: Mapping[str, str], area: pathlib.Path) -> dict[str, str]:
    home = private_directory.make_temporary(area.resolve(), "home-")
    result = dict(environ)
    result.update(
        {
            "HOME": str(home),
            host_homes.CLAUDE_CONFIG_DIR_ENV: str(home / ".claude"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            **{key: str(home / default) for key, default in _XDG_DEFAULTS.items()},
        }
    )
    for key in ("HOME", host_homes.CLAUDE_CONFIG_DIR_ENV, "XDG_STATE_HOME", *_XDG_DEFAULTS):
        pathlib.Path(result[key]).mkdir(parents=True, exist_ok=True)
    return result


def install_write_guard(environ: Mapping[str, str], cwd: pathlib.Path, sandbox: subject_sandbox.Sandbox) -> pathlib.Path:
    path = pathlib.Path(environ[host_homes.CLAUDE_CONFIG_DIR_ENV]) / "settings.json"
    path.write_text(json.dumps(subject_write_guard.claude_settings([cwd], sandbox), ensure_ascii=False), encoding="utf-8")
    return path


def child_environment(source: Mapping[str, str]) -> dict[str, str]:
    result: MutableMapping[str, str] = dict(source)
    strip_inherited_venv(result)
    mcp_environment.strip_conversation_context(result)
    for key in (delegated_session.HANDOFF_PATH_ENV, *_HOOK_MODE_KEYS):
        result.pop(key, None)
    return dict(result)


def _append(evidence: pathlib.Path, record: Mapping[str, object]) -> None:
    with evidence.open("a", encoding="utf-8") as file:
        file.write(json.dumps({"time": datetime.datetime.now().astimezone().isoformat(), **record}, ensure_ascii=False) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atk run-script claude-eval-launch",
        description=(
            "評価用のClaude Codeを、起動ごとに評価領域へ作る新しい専用ホーム（`home-*`）で起動する。"
            "ホーム・Claude設定・XDGの各保存先をその配下に置き、設定・履歴・作業・振り返り待ちの保存先が全て評価領域内と照合できた時だけ起動する。"
            "Claude Codeの設定のenvで保存先の環境変数を上書きする起動は受け付けない。"
            "専用ホームのユーザー設定へ、作業ディレクトリの外を指す編集と担当の起動・追送・停止を拒否するフックを置き、"
            "Bashは試行ごとに作る名前空間の中（外への書き込み・プロセス・ネットワークへ届かない）で実行させる。"
            "名前空間を作れないホストではBashを全部断る。"
            "`-p`の起動では、最終の返答の後に背景の処理（サーバーなど）だけが残れば、2分待ってから止めて終える"
            "（`--input-format`を付けた時と、会話の記録を残さない`--no-session-persistence`を付けた時は止めない）。"
            "フックを無効にする起動（`--bare`、`--safe-mode`、`disableAllHooks`など）は受け付けない。"
            "`--setting-sources`にはuserを含める。"
            "起動の前にagents_serverと同じClaudeの週次枠の判定を通し、止める状態なら起動しない。"
            "外を指す保存先か確かめられない保存先があれば起動せず終了コード3で終わる。"
            f"照合の結果と子の終了コードは評価領域の{EVIDENCE_NAME}へ追記する。Linux専用。"
        ),
    )
    parser.add_argument("--area", type=pathlib.Path, required=True, metavar="DIR", help="評価領域の既存ディレクトリ。")
    parser.add_argument(
        "--cwd",
        type=pathlib.Path,
        required=True,
        metavar="DIR",
        help="子の作業ディレクトリ。評価領域より下の既存ディレクトリ。",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="専用ホームで対話ログインし、--next-trialで区切ったclaude -pの試行を順に実行する。終了時にホームを消す。",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, help="`--`の後に起動するコマンドと引数（例: `claude -p ...`）。")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command = list(args.command)
    if command[:1] == ["--"]:
        command.pop(0)
    if not command:
        print("起動するコマンドを`--`の後に指定する", file=sys.stderr)
        return 2
    area: pathlib.Path = args.area
    if not area.is_absolute() or not area.is_dir():
        print(f"評価領域は既存ディレクトリの絶対パスで指定する: {area}", file=sys.stderr)
        return 2
    cwd = args.cwd.resolve()
    if sys.platform != "linux":
        evidence = area.resolve() / EVIDENCE_NAME
        record = {"area": str(area.resolve()), "cwd": str(cwd), "argv": recorded_argv(command)}
        _append(evidence, {**record, "decision": "refused", "problems": ["Linux以外の保存先の照合は未対応"]})
        print("拒否: Linux以外の保存先の照合は未対応のため起動しない", file=sys.stderr)
        print(
            "次の操作: LinuxのClaude Codeでこの起動口を使うか、合成の確認にとどめる。"
            "通常の環境で直接起動せず、実応答を未確認として残す。",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    commands: list[list[str]] = [[]]
    for arg in command:
        if args.login and arg == "--next-trial":
            commands.append([])
        else:
            commands[-1].append(arg)
    if args.login and any(
        not trial or trial[0] != command[0] or pathlib.Path(trial[0]).name != "claude" or "-p" not in trial
        for trial in commands
    ):
        print("--loginでは各試行をclaude -pで指定する", file=sys.stderr)
        return 2
    environ = isolated_environment(child_environment(os.environ), area)
    previous = signal.signal(signal.SIGTERM, _terminate) if args.login else None
    try:
        if args.login:
            for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
                environ.pop(key, None)
            for trial in commands:
                if code := _run(trial, area, cwd, environ, preflight=True):
                    return code
            for action in ("login", "status"):
                if code := _run([commands[0][0], "auth", action], area, cwd, environ, auth=True):
                    print("認証を確認できないため試行を中止する", file=sys.stderr)
                    return code
        for trial in commands:
            if code := _run(trial, area, cwd, environ):
                return code
        return 0
    finally:
        if args.login:
            try:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                shutil.rmtree(environ["HOME"])
            finally:
                signal.signal(signal.SIGTERM, previous or signal.SIG_DFL)


def _terminate(number: int, _frame: object) -> None:
    raise SystemExit(128 + number)


def _run(
    command: list[str],
    area: pathlib.Path,
    cwd: pathlib.Path,
    environ: dict[str, str],
    *,
    auth: bool = False,
    preflight: bool = False,
) -> int:
    evidence = area.resolve() / EVIDENCE_NAME
    argv = recorded_argv(command)
    record: dict[str, object] = {"area": str(area.resolve()), "cwd": str(cwd), "argv": argv}
    environ[session_activity.LAUNCHER_PID_ENV] = str(os.getpid())
    rows, problems = check(environ, cwd, area, command)
    if not cwd.is_dir():
        problems.append(f"作業ディレクトリが存在しない: {cwd}")
    record.update({"checks": rows, "problems": problems})
    if problems:
        _append(evidence, {**record, "decision": "refused"})
        print("拒否: 保存先またはフックによる隔離を確認できないため起動しない", file=sys.stderr)
        for problem in problems:
            print(f"- {problem}", file=sys.stderr)
        print(f"根拠: {evidence}", file=sys.stderr)
        print(_NEXT_STEP, file=sys.stderr)
        return EXIT_REFUSED
    if preflight:
        return 0
    quota = direct_launch_quota.blocked_reason("claude")
    if quota is not None:
        _append(evidence, {**record, "decision": "refused", "problems": [quota]})
        print(f"拒否: 利用枠の保護によりClaude Codeを起動しない: {quota}", file=sys.stderr)
        return EXIT_REFUSED
    output = (subprocess.DEVNULL if command[-1] == "status" else sys.stderr) if auth else None
    try:
        with contextlib.nullcontext() if auth else subject_sandbox.open_sandbox(cwd, environ) as sandbox:
            if sandbox is not None:
                install_write_guard(environ, cwd, sandbox)
            _append(evidence, {**record, "decision": "launched", "write_roots": [str(cwd)]})
            # 入力を続けて受ける起動では、返答の後の静止は次の発話を待つ状態である。 pyfltr: allow-comment(外部制約)
            takes_more_input = any(argument.startswith("--input-format") for argument in command)
            if not auth and not takes_more_input and _PRINT_OPTIONS.intersection(command):
                projects = pathlib.Path(environ[host_homes.CLAUDE_CONFIG_DIR_ENV]) / "projects"
                outcome = subject_run.run(command, projects, cwd=cwd, env=environ)
            else:
                completed = subprocess.run(command, cwd=cwd, env=environ, stdout=output, check=False)
                outcome = subject_run.Outcome(completed.returncode)
    except subject_sandbox.SandboxError as error:
        _append(evidence, {**record, "decision": "refused", "problems": [str(error)]})
        print(f"拒否: {error}", file=sys.stderr)
        return EXIT_REFUSED
    except KeyboardInterrupt:
        _append(evidence, {"decision": "interrupted", "argv": argv})
        raise
    result = {"returncode": outcome.exit_code, "background_stopped": outcome.background_stopped}
    _append(evidence, {"area": str(area.resolve()), "argv": argv, "decision": "finished", **result})
    return outcome.exit_code


if __name__ == "__main__":
    sys.exit(main())
