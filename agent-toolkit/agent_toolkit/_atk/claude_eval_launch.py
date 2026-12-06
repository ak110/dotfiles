from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
from collections.abc import Mapping, MutableMapping, Sequence

from agent_toolkit._common import (
    delegated_session,
    host_homes,
    mcp_environment,
    private_directory,
    runtime_environment,
    state_paths,
)
from agent_toolkit._common.inherited_venv import strip_inherited_venv

EVIDENCE_NAME = "launch-evidence.jsonl"
EXIT_REFUSED = 3
_XDG_DEFAULTS = {"XDG_CONFIG_HOME": ".config", "XDG_DATA_HOME": ".local/share", "XDG_CACHE_HOME": ".cache"}
_LOCATION_KEYS = ("HOME", host_homes.CLAUDE_CONFIG_DIR_ENV, "XDG_STATE_HOME", *_XDG_DEFAULTS)
_INLINE_SETTINGS = "<--settingsのインラインJSON。値は記録しない>"
_NEXT_STEP = (
    "次の操作: 外を指す保存先を評価領域内へ直すか`--isolate`を付け、同じ起動口で再照合する。"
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
    home = pathlib.Path(environ.get("HOME", ""))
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
    home = environ.get("HOME", "")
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


_TREE_DEFAULTS = {**_XDG_DEFAULTS, "XDG_STATE_HOME": ".local/state"}


def _outside_links(tree: pathlib.Path, root: pathlib.Path) -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    for current, dirnames, filenames in os.walk(tree):
        for name in [*dirnames, *filenames]:
            path = pathlib.Path(current) / name
            if path.is_symlink() and not path.resolve().is_relative_to(root):
                found.append(path)
    return found


def check(
    environ: Mapping[str, str], cwd: pathlib.Path, area: pathlib.Path, command: Sequence[str]
) -> tuple[list[dict[str, object]], list[str]]:
    root = area.resolve()
    rows: list[dict[str, object]] = []
    problems: list[str] = []
    import pwd  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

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
        trees = [
            locations["CLAUDE_CONFIG_DIR"],
            locations["agent-toolkit state"],
            *(
                pathlib.Path(environment.get(key) or locations["HOME"] / default) / "claude"
                for key, default in _TREE_DEFAULTS.items()
            ),
        ]
        for tree in trees:
            if tree.is_dir() and tree.resolve().is_relative_to(root):
                problems.extend(
                    f"{label}: {link} のリンク先が評価領域の外を指す（{link.resolve()}）" for link in _outside_links(tree, root)
                )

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
        overrides = settings.get("env") if isinstance(settings, dict) else None
        if not isinstance(overrides, dict):
            continue
        changed = {key: str(value) for key, value in overrides.items() if key in _LOCATION_KEYS}
        if changed:
            judge(f"{name}のenv", {**environ, **changed})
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


def child_environment(source: Mapping[str, str]) -> dict[str, str]:
    result: MutableMapping[str, str] = dict(source)
    strip_inherited_venv(result)
    mcp_environment.strip_conversation_context(result)
    result.pop(delegated_session.HANDOFF_PATH_ENV, None)
    return dict(result)


def _append(evidence: pathlib.Path, record: Mapping[str, object]) -> None:
    with evidence.open("a", encoding="utf-8") as file:
        file.write(json.dumps({"time": datetime.datetime.now().astimezone().isoformat(), **record}, ensure_ascii=False) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atk run-script claude-eval-launch",
        description=(
            "評価用のClaude Codeを、設定・履歴・作業・振り返り待ちの保存先が全て評価領域内と照合できた環境でだけ起動する。"
            "外を指す保存先か確かめられない保存先があれば起動せず終了コード3で終わる。"
            f"照合の結果と子の終了コードは評価領域の{EVIDENCE_NAME}へ追記する。Linux専用。"
        ),
    )
    parser.add_argument("--area", type=pathlib.Path, required=True, metavar="DIR", help="評価領域の既存ディレクトリ。")
    parser.add_argument(
        "--cwd", type=pathlib.Path, required=True, metavar="DIR", help="子の作業ディレクトリ。評価領域内の既存ディレクトリ。"
    )
    parser.add_argument(
        "--isolate",
        action="store_true",
        help="起動ごとに評価領域へ新しい専用ホーム（`home-*`）を作り、Claude設定・XDGの各保存先をその配下へ組み直して再照合してから起動する。",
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
    evidence = area.resolve() / EVIDENCE_NAME
    argv = recorded_argv(command)
    record: dict[str, object] = {"area": str(area.resolve()), "cwd": str(cwd), "argv": argv, "isolate": args.isolate}
    if sys.platform != "linux":
        _append(evidence, {**record, "decision": "refused", "problems": ["Linux以外の保存先の照合は未対応"]})
        print("拒否: Linux以外の保存先の照合は未対応のため起動しない", file=sys.stderr)
        print(
            "次の操作: LinuxのClaude Codeでこの起動口を使うか、合成の確認にとどめる。"
            "通常の環境で直接起動せず、実応答を未確認として残す。",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    environ = child_environment(os.environ)
    if args.isolate:
        rows, problems = check(environ, cwd, area, command)
        record["before_isolation"] = {"checks": rows, "problems": problems}
        environ = isolated_environment(environ, area)
    rows, problems = check(environ, cwd, area, command)
    if not cwd.is_dir():
        problems.append(f"作業ディレクトリが存在しない: {cwd}")
    record.update({"checks": rows, "problems": problems})
    if problems:
        _append(evidence, {**record, "decision": "refused"})
        print("拒否: 保存先を評価領域内と確かめられないため起動しない", file=sys.stderr)
        for problem in problems:
            print(f"- {problem}", file=sys.stderr)
        print(f"根拠: {evidence}", file=sys.stderr)
        print(_NEXT_STEP, file=sys.stderr)
        return EXIT_REFUSED
    _append(evidence, {**record, "decision": "launched"})
    returncode = subprocess.run(command, cwd=cwd, env=environ, check=False).returncode
    _append(evidence, {"area": str(area.resolve()), "argv": argv, "decision": "finished", "returncode": returncode})
    return returncode


if __name__ == "__main__":
    sys.exit(main())
