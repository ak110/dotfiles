"""Windowsレジストリキーを、Windows標準の`reg export`で.reg形式に書き出す。  pyfltr: allow-comment"""

import argparse
import pathlib
import subprocess
import sys
import tempfile

from agent_toolkit._atk import outcome


def main() -> None:
    if sys.platform != "win32":
        print(("reg-export は Windows 専用です。対象レジストリがあるWindowsでregExportを実行してください。"), file=sys.stderr)
        sys.exit(1)
    outcome.force_utf8_stdio()
    parser = argparse.ArgumentParser(description="レジストリキーを .reg 形式でエクスポートする")
    parser.add_argument("key", help="例: HKCU\\Software\\MyApp")
    parser.add_argument("-o", "--output", type=pathlib.Path, help="出力先 (.reg)。未指定なら stdout")
    args = parser.parse_args()
    sys.exit(export_key(args.key, args.output))


def export_key(key: str, output: pathlib.Path | None) -> int:
    """キーの配下を書き出し、`reg.exe`の終了コードを返す。  pyfltr: allow-comment"""
    with tempfile.TemporaryDirectory() as directory:
        target = pathlib.Path(directory) / "export.reg" if output is None else output
        result = subprocess.run(["reg", "export", key, str(target), "/y"], check=False, stdout=subprocess.DEVNULL)
        if result.returncode == 0 and output is None:
            sys.stdout.write(target.read_text(encoding="utf-16"))
    return result.returncode


if __name__ == "__main__":
    main()
