from __future__ import annotations

import sys
from unittest.mock import patch

import pytest

from agent_toolkit._atk import verification_runner


@pytest.mark.parametrize(
    ("arguments", "launcher"),
    [
        (["--launcher", "uvx"], ["tool", "run", "--from", "pyfltr2"]),
        ([], ["run", "--frozen"]),
    ],
)
def test_pyfltr_launcher(arguments: list[str], launcher: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["verification", *arguments, "fast", "--help"])
    monkeypatch.setattr(verification_runner.shutil, "which", lambda _: "uv")
    with patch.object(verification_runner.subprocess, "call", return_value=0) as run:
        assert verification_runner.main() == 0
    run.assert_called_once_with(["uv", *launcher, "pyfltr", "fast", "--help"])
