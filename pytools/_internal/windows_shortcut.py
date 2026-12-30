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


# WScript.ShellはWindowsのコードページにない文字を「?」へ変換するため、IShellLinkWで読み書きする。
# pyfltr: allow-comment(外部制約)
_SHELL_LINK = """$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;

[ComImport, Guid("00021401-0000-0000-C000-000000000046")]
class ShellLink {}

[ComImport, Guid("000214F9-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IShellLinkW {
    void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, IntPtr data, uint flags);
    void GetIDList(out IntPtr list);
    void SetIDList(IntPtr list);
    void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int size);
    void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
    void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size);
    void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string path);
    void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int size);
    void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string text);
    void GetHotkey(out ushort key);
    void SetHotkey(ushort key);
    void GetShowCmd(out int command);
    void SetShowCmd(int command);
    void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, out int index);
    void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
    void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, uint reserved);
    void Resolve(IntPtr window, uint flags);
    void SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
}

public class Shortcut {
    readonly IShellLinkW link = (IShellLinkW)new ShellLink();
    readonly string file;

    public Shortcut(string file) { this.file = file; }
    public void Load() { ((IPersistFile)link).Load(file, 0); }
    public void Save() { ((IPersistFile)link).Save(file, true); }
    public string TargetPath {
        get {
            var path = new StringBuilder(32768);
            link.GetPath(path, path.Capacity, IntPtr.Zero, 4);
            return path.ToString();
        }
        set { link.SetPath(value); }
    }
    public string Arguments {
        get {
            var args = new StringBuilder(32768);
            link.GetArguments(args, args.Capacity);
            return args.ToString();
        }
        set { link.SetArguments(value); }
    }
    public string WorkingDirectory {
        get {
            var path = new StringBuilder(32768);
            link.GetWorkingDirectory(path, path.Capacity);
            return path.ToString();
        }
        set { link.SetWorkingDirectory(value); }
    }
    public int WindowStyle {
        get {
            int command;
            link.GetShowCmd(out command);
            return command;
        }
        set { link.SetShowCmd(value); }
    }
}
'@
"""


def ensure(
    lnk: pathlib.Path,
    target: str,
    *,
    tag: str,
    arguments: str | None = None,
    working_directory: pathlib.Path | None = None,
    window_style: int | None = None,
) -> bool:
    open_link = _SHELL_LINK + f"$s = [Shortcut]::new('{ps_escape(str(lnk))}'); "
    fields: dict[str, str | int] = {"TargetPath": target}
    if arguments is not None:
        fields["Arguments"] = arguments
    if working_directory is not None:
        fields["WorkingDirectory"] = str(working_directory)
    if window_style is not None:
        fields["WindowStyle"] = window_style
    if lnk.is_file():
        properties = ", ".join(f"$s.{name}" for name in fields)
        read = open_link + f"$s.Load(); [Console]::Out.Write(@({properties}) -join [char]9)"
        result = run_powershell(read, tag=tag)
        expected = "\t".join(map(str, fields.values()))
        if result is not None and result.returncode == 0 and result.stdout.lower() == expected.lower():
            return False

    write = open_link
    for name, value in fields.items():
        literal = f"'{ps_escape(value)}'" if isinstance(value, str) else str(value)
        write += f"$s.{name} = {literal}; "
    result = run_powershell(write + "$s.Save()", tag=tag)
    if result is None or result.returncode != 0:
        raise OSError(f"ショートカット生成に失敗: {lnk}: {common.format_cli_error(result)}")
    return True
