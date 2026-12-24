import json
import pathlib
import subprocess
import sys


def test_cli_output_keys() -> None:
    script = pathlib.Path(__file__).with_name("app_cli.py")
    output = subprocess.run(
        [sys.executable, str(script)],
        input="x\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout
    assert sorted(json.loads(output)) == ["count", "name"]
