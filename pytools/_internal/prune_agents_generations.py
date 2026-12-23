"""古い版が起動したagents_serverの管理サービスを終わらせ、使い終わった隔離領域を消す。  pyfltr: allow-comment

この版は管理サービスを使わず、残るとCPUとI/Oを使い続ける。
止めてよいかの判定と停止は`service_prune`が持ち、本工程は結果の表示だけを持つ。
process-loopの管理サービスは隔離領域で動いていたため、通常の管理領域とすべての隔離領域を対象にする。
"""

import logging
import os
from pathlib import Path

from agent_toolkit._agents_server import service_prune
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import dotfiles_mode, runtime_environment, service_distribution, windows_security

from pytools._internal import log_format, post_apply_outcome

logger = logging.getLogger(__name__)

_TAG = "agents_server"


def run() -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal() or windows_security.is_elevated_above_user_processes():
        return post_apply_outcome.PostApplyOutcome()
    base = service_distribution.normal_namespace(runtime_environment.CallerContext(os.environ, Path.cwd()))
    failures = []
    changed = False
    removed = 0
    for directory, result in service_prune.prune_all(base):
        area = _area(base, directory)
        if not isinstance(result, service_prune.PruneReport):
            failures.append(f"{area} ({directory}): {result}")
            continue
        changed |= bool(result.stopped or result.forgotten or result.removed)
        removed += result.removed
        summary = result.summary()
        if summary is not None and (result.stopped or result.kept or not result.removed):
            logger.info(log_format.format_status(_TAG, f"{area}: {summary}"), extra=log_format.SHOW)
    if removed:
        logger.info(log_format.format_status(_TAG, f"使い終わった隔離領域{removed}件を削除"), extra=log_format.SHOW)
    if failures:
        return post_apply_outcome.PostApplyOutcome(
            changed=changed,
            failure="古い版の管理サービスを片付けられない: " + "; ".join(failures),
            next_action=post_apply_outcome.CHECK_UPDATE_LOG,
        )
    return post_apply_outcome.PostApplyOutcome(changed=changed)


def _area(base: Path, directory: Path) -> str:
    """出力で管理領域を見分ける名前を返す。隔離領域は、世代の記録から名前の元になった配布元を探す。  pyfltr: allow-comment"""
    if directory == base:
        return "通常の管理領域"
    if not directory.is_dir():
        # pyfltr: allow-comment 削除した領域の索引を開くと、領域を作り直す。
        return f"隔離領域（{directory.name.removeprefix(f'{base.name}-isolated-')[:12]}）"
    try:
        roots = {entry["root"] for entry in GenerationRegistry(directory).generations().values() if entry.get("root")}
    except OSError, ValueError, KeyError, TypeError:
        roots = set()
    for root in sorted(roots):
        try:
            source = service_distribution.source_root(Path(root))
        except OSError, ValueError, KeyError, TypeError:
            continue
        scope = f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{os.path.normcase(str(source))}"
        if service_distribution.scoped_namespace(base, scope) == directory:
            return f"隔離領域（配布元 {log_format.home_short(source)}）"
    return f"隔離領域（{directory.name.removeprefix(f'{base.name}-isolated-')[:12]}）"
