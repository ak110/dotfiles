import pathlib
import subprocess
import sys


def run_plugin(name: str, text: str) -> str:
    script = pathlib.Path(__file__).with_name(f"{name}.py")
    return subprocess.run(
        [sys.executable, str(script)],
        input=text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout
