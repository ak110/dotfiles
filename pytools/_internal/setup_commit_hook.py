"""dotfilesの作業ツリーにcommit時とpush前の検査のhookがなければ導入する。

pre-commitはprekの検査、pre-pushは配布プラグインのバージョン検査（`make install-plugin-version-hook`と同じ本文）である。
hookがないと、エージェントのセッションが設定する`core.hooksPath`の転送は何もせずに終わり、
検査が何も出さずに省かれ、CIで初めて失敗が見つかる。
両hookは本リポジトリの検査に必要なため、消えていればupdate-dotfilesのたびに入れ直す（入れない設定は持たない）。
prekがない環境はdotfilesを開発に使っていないため、どちらのhookも入れず、案内もしない。
prekがあって導入できないときは、検査が省かれたままになるため案内する。
既存のhookは変えない。ユーザーが`core.hooksPath`でGitディレクトリの外にhookを置いているときは、
その先が他のリポジトリと共有されうるため書き込まず、案内もしない。
pyfltr: allow-comment
"""

import logging
import os
import shutil
from pathlib import Path

from pytools._internal import common, post_apply_outcome

logger = logging.getLogger(__name__)

_TAG = "commit hook"
_CONFIG = ".pre-commit-config.yaml"
_TIMEOUT = 60.0
# エージェントのセッションが渡すGitの一時設定（core.hooksPathの転送）を、hookの解決と導入に使わない。  pyfltr: allow-comment
_SESSION_CONFIG = {"GIT_CONFIG_PARAMETERS": "", "GIT_CONFIG_COUNT": "0"}
PRE_PUSH = '#!/bin/sh\nexec uv run --frozen python scripts/check_plugin_version.py --pre-push "$@"\n'


def run(root: Path | None = None) -> post_apply_outcome.PostApplyOutcome:
    root = root or common.find_dotfiles_root()
    if root is None or not (root / _CONFIG).is_file():
        return post_apply_outcome.PostApplyOutcome()
    prek = _prek(root)
    if prek is None:
        logger.debug("prekが無いため、開発環境の無い環境としてhookを入れない: %s", root)
        return post_apply_outcome.PostApplyOutcome()
    results = [_install_pre_commit(root, prek), _install_pre_push(root)]
    return post_apply_outcome.PostApplyOutcome(
        changed=any(changed for changed, _ in results),
        notices=tuple(notice for _, notice in results if notice is not None),
    )


def _install_pre_commit(root: Path, prek: str) -> tuple[bool, post_apply_outcome.PostApplyNotice | None]:
    hook = _hook_path(root, "pre-commit")
    if hook is None or hook.exists():
        return False, None
    result = common.run_subprocess(
        [prek, "install", "-c", _CONFIG], cwd=root, timeout=_TIMEOUT, tag=_TAG, env_overrides=_SESSION_CONFIG
    )
    if result is not None and result.returncode == 0 and hook.exists():
        return True, None
    detail = result.stderr.strip() if result is not None else "起動に失敗した"
    return False, _notice(root, hook, detail, f"prek install -c {_CONFIG}")


def _install_pre_push(root: Path) -> tuple[bool, post_apply_outcome.PostApplyNotice | None]:
    hook = _hook_path(root, "pre-push")
    if hook is None or hook.exists() or hook.is_symlink():
        return False, None
    try:
        hook.parent.mkdir(parents=True, exist_ok=True)
        with hook.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(PRE_PUSH)
        hook.chmod(0o755)
    except OSError as error:
        return False, _notice(root, hook, str(error), "make install-plugin-version-hook")
    return True, None


def _notice(root: Path, hook: Path, detail: str, command: str) -> post_apply_outcome.PostApplyNotice:
    return post_apply_outcome.PostApplyNotice(
        f"dotfilesに検査のhook（{hook}）が無く、導入できなかった（{detail}）。"
        f"検査が動かないため、{root}で`{command}`を実行する。",
        command=command,
    )


def _hook_path(root: Path, name: str) -> Path | None:
    result = common.run_subprocess(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir", "--git-path", f"hooks/{name}"],
        cwd=root,
        timeout=_TIMEOUT,
        tag=_TAG,
        env_overrides=_SESSION_CONFIG,
    )
    lines = [] if result is None or result.returncode != 0 else result.stdout.splitlines()
    if len(lines) != 2:
        return None
    common_dir, hook = (Path(line).resolve() for line in lines)
    return hook if hook.is_relative_to(common_dir) else None


def _prek(root: Path) -> str | None:
    if found := shutil.which("prek"):
        return found
    scripts = root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    return shutil.which("prek", path=str(scripts))
