from __future__ import annotations

import contextlib
import io
import os
import pathlib
import re
import subprocess
import sys
import tempfile
from collections.abc import Generator

_MEMORY = pathlib.Path("/dev/shm")  # noqa: S108 -- 実行ごとの専用ディレクトリだけを作る


@contextlib.contextmanager
def _temporary_root(memory: pathlib.Path) -> Generator[str | None]:
    """Claude Codeの試験の道具は、1件ごとに`TMPDIR`へ試験用のプラグインを書き、その時間も1件の上限（5秒）に含める。
    ほかの処理の書き込みを待つ間に、フックを変えていない候補が落ちた（2027年1月1日、euryaleのext3。11ファイルの最初の試験）。
    メモリー上の領域がないOSでは、標準の一時領域のまま動かす。 pyfltr: allow-comment(外部制約)
    """
    with contextlib.ExitStack() as stack:
        root = None
        if memory.is_dir():
            with contextlib.suppress(OSError):
                root = stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="hook-tests-", dir=memory, ignore_cleanup_errors=True)
                )
        yield root


def _failures(output: str) -> list[str]:
    """`atk lane`は出力の末尾だけを残し、提出を止めた11件のうち9件の名前が分からなくなった。
    pyfltr: allow-comment(判断の理由)
    """
    found: list[str] = []
    file, failed = "", False
    for line in output.splitlines():
        if re.fullmatch(r"\S+\.test\.tsx?:", line):
            file = line
        if line.startswith("(fail) "):
            found.append(f"{file} {line}")
            failed = True
        elif failed and line.startswith("  "):
            found.append(line)
        else:
            failed = False
    return found


def main(memory: pathlib.Path = _MEMORY) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    with _temporary_root(memory) as root:
        environment = os.environ if root is None else {**os.environ, "TMPDIR": root}
        completed = subprocess.run(
            ["claude", "plugin", "test", "agent-toolkit"],
            check=False,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    output = completed.stdout.decode("utf-8", errors="replace")
    print(output, end="", flush=True)
    if completed.returncode and (failures := _failures(output)):
        print("\n不合格の試験:", *failures, sep="\n", flush=True)
    return completed.returncode


if __name__ == "__main__":
    sys.exit(main())
