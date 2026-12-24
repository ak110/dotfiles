"""`common`はPEP 723の単独スクリプトからも読み込まれ、`agent_toolkit`を解決できない場合があるため、`agent_toolkit`に依存
する本処理は`common`から分けている。 pyfltr: allow-comment(判断の理由)
"""

import subprocess
from pathlib import Path

from agent_toolkit._git import stale_lock

from pytools._internal import common


def run_git_with_lock_recovery(
    cmd: list[str], *, repo: Path, tag: str | None = None, timeout: float | None = None
) -> subprocess.CompletedProcess[str] | None:
    result = common.run_subprocess(cmd, tag=tag, timeout=timeout)
    if result is None or result.returncode == 0 or ".lock" not in result.stderr:
        return result
    recovery = stale_lock.recover_after_failure(result.stderr, repo, wait_seconds=stale_lock.lock_wait_seconds(timeout))
    if recovery.retry:
        return common.run_subprocess(cmd, tag=tag, timeout=timeout)
    if recovery.diagnosis is None:
        return result
    guidance = "所有者が終了していることを確かめ、ロックを手動で削除してから再実行してください。"
    stderr = f"{result.stderr}\n{recovery.diagnosis.text(guidance)}"
    return subprocess.CompletedProcess(cmd, result.returncode, result.stdout, stderr)
