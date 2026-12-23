import ctypes
import types

import pytest

from pytools import run_as_admin


def test_arguments_reach_program_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """期待値は、Windowsのプログラムが引数を分ける規則（CommandLineToArgvW）による表記。  pyfltr: allow-comment"""
    received: list[object] = []

    def execute(*arguments: object) -> int:
        received.extend(arguments)
        return 42

    monkeypatch.setattr(
        ctypes, "windll", types.SimpleNamespace(shell32=types.SimpleNamespace(ShellExecuteW=execute)), raising=False
    )
    run_as_admin.run_elevated("tool.exe", ["C:\\My Files\\", "", 'say "hi"', "plain"])
    assert received[2:4] == ["tool.exe", '"C:\\My Files\\\\" "" "say \\"hi\\"" plain']
