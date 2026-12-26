import pathlib
import subprocess
import sys

from agent_toolkit._common import module_launch, session_review, windows_job


def main() -> int:
    root = pathlib.Path(__file__).resolve().parents[2]
    code = 1
    try:
        code = subprocess.run(
            module_launch.command(root, root / "agent_toolkit" / "atk.py", *sys.argv[1:]),
            stdin=subprocess.DEVNULL,
            creationflags=windows_job.CREATE_NO_WINDOW,
            check=False,
        ).returncode
        return code
    finally:
        session_review.launch_exited(code)


if __name__ == "__main__":
    sys.exit(main())
