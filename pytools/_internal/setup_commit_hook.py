"""dotfilesの作業ツリーにcommit時の検査（prekのpre-commit hook）が無ければ導入する。

hookが無いと、エージェントのセッションが設定する`core.hooksPath`の転送は何もせずに終わり、
commit時の検査が何も出さずに省かれ、CIで初めて失敗が見つかる。
既存のhookと、ユーザーが設定した`core.hooksPath`は変えない（prekは`--force`無しでは導入を断る）。
pyfltr: allow-comment
"""

import os
import shutil
from pathlib import Path

from pytools._internal import common, post_apply_outcome

_TAG = "commit hook"
_CONFIG = ".pre-commit-config.yaml"
_TIMEOUT = 60.0
# エージェントのセッションが渡すGitの一時設定（core.hooksPathの転送）を、hookの解決と導入に使わない。  pyfltr: allow-comment
_SESSION_CONFIG = {"GIT_CONFIG_PARAMETERS": "", "GIT_CONFIG_COUNT": "0"}


def run(root: Path | None = None) -> post_apply_outcome.PostApplyOutcome:
    root = root or common.find_dotfiles_root()
    if root is None or not (root / _CONFIG).is_file():
        return post_apply_outcome.PostApplyOutcome()
    hook = _hook_path(root)
    if hook is None or hook.exists():
        return post_apply_outcome.PostApplyOutcome()
    command = f"prek install -c {_CONFIG}"
    prek = _prek(root)
    result = (
        None
        if prek is None
        else common.run_subprocess(
            [prek, "install", "-c", _CONFIG], cwd=root, timeout=_TIMEOUT, tag=_TAG, env_overrides=_SESSION_CONFIG
        )
    )
    if result is not None and result.returncode == 0 and hook.exists():
        return post_apply_outcome.PostApplyOutcome(changed=True)
    detail = "prekが見つからない" if prek is None else (result.stderr.strip() if result is not None else "起動に失敗した")
    return post_apply_outcome.PostApplyOutcome(
        notices=(
            post_apply_outcome.PostApplyNotice(
                f"dotfilesにcommit時の検査のhook（{hook}）が無く、導入できなかった（{detail}）。"
                f"commit時の検査が動かないため、{root}で`{command}`を実行する。",
                command=command,
            ),
        )
    )


def _hook_path(root: Path) -> Path | None:
    result = common.run_subprocess(
        ["git", "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-commit"],
        cwd=root,
        timeout=_TIMEOUT,
        tag=_TAG,
        env_overrides=_SESSION_CONFIG,
    )
    if result is None or result.returncode != 0 or not result.stdout.strip():
        return None
    return Path(result.stdout.strip())


def _prek(root: Path) -> str | None:
    if found := shutil.which("prek"):
        return found
    scripts = root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    return shutil.which("prek", path=str(scripts))
