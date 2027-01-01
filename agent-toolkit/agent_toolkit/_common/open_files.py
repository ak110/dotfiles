"""Windowsの`psutil`は、名前を100ミリ秒で読めないハンドルがあると、読むスレッドを強制終了する。
そのスレッドがDLLの読み込みのロックを持っていると、呼び出したプロセスが終了の処理で止まり続けるため、使い捨ての子で読む
（2026-12-30のsthenoで、仕事を終えた振り返りが2日残った）。 pyfltr: allow-comment(外部制約)
"""

import json
import subprocess
import sys
from collections.abc import Iterable

import psutil

from agent_toolkit._common import process_tree, windows_job

# 2027-01-01のsthenoでは426件で60.5秒、1件の最大は5.2秒だった。 pyfltr: allow-comment(外部制約)
_TIMEOUT_BASE_SECONDS = 60.0
_TIMEOUT_SECONDS_PER_PROCESS = 1.0

# 子も同じ理由で終了の処理で止まりうるため、自分を強制終了する。 pyfltr: allow-comment(判断の理由)
_READER = """
import json, sys
from agent_toolkit._common import open_files
print(json.dumps(open_files.read(map(int, sys.argv[1:]))), flush=True)
open_files.psutil.Process().kill()
"""


def read(pids: Iterable[int]) -> dict[int, list[str]]:
    found = {}
    for pid in pids:
        try:
            found[pid] = [opened.path for opened in psutil.Process(pid).open_files()]
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
    return found


def paths(pids: Iterable[int]) -> dict[int, list[str]]:
    if sys.platform != "win32":
        return read(pids)
    arguments = [str(pid) for pid in pids]
    if not arguments:
        return {}
    # `sys.path`は環境変数でなく引数で渡し、対象のプロセスの環境へ影響させない。 pyfltr: allow-comment(判断の理由)
    reader = f"import sys; sys.path[:] = {sys.path!r}\n{_READER}"
    result = process_tree.run_with_timeout(
        [sys.executable, "-c", reader, *arguments],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_TIMEOUT_BASE_SECONDS + _TIMEOUT_SECONDS_PER_PROCESS * len(arguments),
        creationflags=windows_job.CREATE_NO_WINDOW,
    )
    try:
        return {int(pid): opened for pid, opened in json.loads(result.stdout).items()}
    except ValueError as error:
        raise OSError(f"開いているファイルを読めません: {result.stderr.strip()[-500:]}") from error
