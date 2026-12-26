import base64
import pathlib
import subprocess

from pytools._internal import common


def ps_escape(value: str) -> str:
    return value.replace("'", "''")


def run_powershell(script: str, *, tag: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str] | None:
    source = "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n" + script
    return common.run_subprocess(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(source.encode("utf-16le")).decode("ascii"),
        ],
        timeout=timeout,
        tag=tag,
    )


def ensure(
    lnk: pathlib.Path,
    target: str,
    *,
    tag: str,
    arguments: str | None = None,
    working_directory: pathlib.Path | None = None,
    window_style: int | None = None,
) -> bool:
    open_link = (
        "$ErrorActionPreference = 'Stop'; "
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{ps_escape(str(lnk))}'); "
    )
    if lnk.is_file():
        read = open_link + "[Console]::Out.Write($s.TargetPath); "
        if arguments is not None:
            read += "[Console]::Out.Write([char]9); [Console]::Out.Write($s.Arguments)"
        result = run_powershell(read, tag=tag)
        expected = target if arguments is None else f"{target}\t{arguments}"
        if result is not None and result.returncode == 0 and result.stdout.lower() == expected.lower():
            return False

    write = open_link + f"$s.TargetPath = '{ps_escape(target)}'; "
    if arguments is not None:
        write += f"$s.Arguments = '{ps_escape(arguments)}'; "
    if working_directory is not None:
        write += f"$s.WorkingDirectory = '{ps_escape(str(working_directory))}'; "
    if window_style is not None:
        write += f"$s.WindowStyle = {window_style}; "
    result = run_powershell(write + "$s.Save()", tag=tag)
    if result is None or result.returncode != 0:
        raise OSError(f"ショートカット生成に失敗: {lnk}: {common.format_cli_error(result)}")
    return True
