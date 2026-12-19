from __future__ import annotations

import argparse
import os
import pathlib
import shlex
import shutil
import subprocess
from collections.abc import Sequence

from agent_toolkit._atk.managed_temp.creation import create_output_temp
from agent_toolkit._common import next_action


def _with_basetemp(arguments: Sequence[str], path: pathlib.Path) -> list[str] | None:
    args = list(arguments)
    end = args.index("--") if "--" in args else len(args)
    indices = [i for i, arg in enumerate(args[:end]) if arg == "--pytest-args" or arg.startswith("--pytest-args=")]
    if len(indices) > 1:
        return None
    index = indices[0] if indices else end
    last = index
    pytest_args: list[str] = []
    if indices:
        _, equal, value = args[index].partition("=")
        last = index + 1
        if not equal:
            if last == end or args[last].startswith("--"):
                return None
            value = args[last]
            last += 1
        pytest_args = shlex.split(value)
        if any(arg == "--basetemp" or arg.startswith("--basetemp=") for arg in pytest_args):
            return None
    pytest_args.insert(0, f"--basetemp={path.as_posix()}")
    return [*args[:index], f"--pytest-args={shlex.join(pytest_args)}", *args[last:]]


def _requests_short_checks(mode: str, arguments: list[str]) -> bool:
    if mode != "run":
        return False
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--commands", action="append", default=[])
    parser.add_argument("--short-static", default="")
    parser.add_argument("--pytest-args")
    try:
        options, _ = parser.parse_known_args(arguments)
    except argparse.ArgumentError:
        return False
    commands = {name for group in options.commands for name in group.split(",")}
    requested = {name.strip() for name in options.short_static.split(",")}
    return (
        options.pytest_args is None
        and bool(commands)
        and commands.isdisjoint({"", "pytest", "test", "fast"})
        and commands <= requested
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="既存のpyfltr CLIへ、呼出しごとのfixture用一時領域を渡す。")
    parser.add_argument("--launcher", choices=("uv-run", "uvx"), default="uv-run", help="pyfltrの起動方法（既定: uv-run）")
    parser.add_argument("mode", choices=("run", "fast", "ci"), help="pyfltrの検証モード")
    parser.add_argument("arguments", nargs=argparse.REMAINDER, help="検証モードの後ろからpyfltrに渡す引数")
    options = parser.parse_args()
    executable = shutil.which("uv")
    if executable is None:
        next_action.report_failure("uvが見つからない", next_action="uvを導入し、同じ検証を実行してください。")
        return 127
    launcher = ["run", "--frozen"] if options.launcher == "uv-run" else ["tool", "run", "--from", "pyfltr2"]
    command = [executable, *launcher, "pyfltr", options.mode]
    arguments = options.arguments
    if any(argument in {"-h", "--help"} for argument in arguments):
        return subprocess.call([*command, *arguments])  # noqa: S603
    path = create_output_temp("verification").resolve() / "pytest"
    if _requests_short_checks(options.mode, arguments):
        # 検査別引数で枠待ちを起こさず、別名で起動するpytestの一時領域も分ける。  pyfltr: allow-comment
        addopts = shlex.join([f"--basetemp={path.as_posix()}"])
        env = {**os.environ, "PYTEST_ADDOPTS": f"{os.environ.get('PYTEST_ADDOPTS', '')} {addopts}"}
        return subprocess.call([*command, *arguments], env=env)  # noqa: S603
    prepared = _with_basetemp(arguments, path)
    return subprocess.call([*command, *(arguments if prepared is None else prepared)])  # noqa: S603


if __name__ == "__main__":
    raise SystemExit(main())
