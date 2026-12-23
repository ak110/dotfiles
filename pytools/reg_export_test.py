import pathlib
import subprocess
import sys

import pytest

_KEY = "HKCU\\Software\\dotfiles-reg-export-test"


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsのレジストリを使う")
def test_exported_file_restores_values(tmp_path: pathlib.Path) -> None:
    """引用符・円記号・バイナリ・既定の値を書き出し、削除した後に同じ内容へ戻せる。  pyfltr: allow-comment"""
    values = [
        ["/v", 'a"b\\c', "/t", "REG_SZ", "/d", 'C:\\日本語 "x"\\'],
        ["/v", "bin", "/t", "REG_BINARY", "/d", "00ff10"],
        ["/v", "multi", "/t", "REG_MULTI_SZ", "/d", "x\\0y"],
        ["/ve", "/d", "既定"],
    ]

    def reg(*arguments: str) -> str:
        return subprocess.run(["reg", *arguments], check=True, capture_output=True, text=True).stdout

    output = tmp_path / "export.reg"
    command = [sys.executable, "-m", "pytools.reg_export", _KEY]
    try:
        for value in values:
            reg("add", _KEY, *value, "/f")
        before = reg("query", _KEY)
        assert subprocess.run([*command, "-o", str(output)], check=False).returncode == 0
        text = subprocess.run(command, check=True, capture_output=True, encoding="utf-8").stdout
        reg("delete", _KEY, "/f")
        reg("import", str(output))
        assert reg("query", _KEY) == before
        assert "Windows Registry Editor Version 5.00" in text
    finally:
        subprocess.run(["reg", "delete", _KEY, "/f"], check=False, capture_output=True)
    assert subprocess.run([*command, "-o", str(output)], check=False, capture_output=True).returncode == 1
