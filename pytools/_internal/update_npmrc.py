"""npmは`~/.npmrc`の`min-release-age`（日数）を読み、pnpmのキー`minimum-release-age`（分）を`~/.npmrc`へ書くとnpmが未知
の設定として警告する。 pyfltr: allow-comment(外部制約)
"""

import logging
import os
import re
import shutil
from pathlib import Path

from pytools._internal import common, log_format, post_apply_outcome

logger = logging.getLogger(__name__)

_NPM_KEY = "min-release-age"
_NPM_VALUE = "1"
_NPM_LINE = f"{_NPM_KEY}={_NPM_VALUE}"
_NPM_PATTERN = re.compile(rf"^{re.escape(_NPM_KEY)}=.*$", re.MULTILINE)
_PNPM_KEY = "minimum-release-age"
_PNPM_VALUE = "1440"

_LEGACY_NPMRC_PATTERN = re.compile(rf"^{re.escape(_PNPM_KEY)}=.*(?:\n|$)", re.MULTILINE)
_PNPM_TIMEOUT = 60.0


def run(npmrc_path: Path | None = None) -> post_apply_outcome.PostApplyOutcome:
    path = npmrc_path if npmrc_path is not None else Path.home() / ".npmrc"
    try:
        return post_apply_outcome.PostApplyOutcome(changed=_update_npmrc(path))
    except OSError as error:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"{log_format.home_short(path)} の更新に失敗: {error}",
            next_action="ファイルの権限を確認して`update-dotfiles`を再実行する。",
        )


def configure_pnpm() -> post_apply_outcome.PostApplyOutcome:
    try:
        return post_apply_outcome.PostApplyOutcome(changed=_update_pnpm_global())
    except _PnpmConfigError as error:
        return post_apply_outcome.PostApplyOutcome(
            failure=str(error),
            next_action="問題を解消した後に`update-dotfiles`を再実行する。",
        )


class _PnpmConfigError(Exception):
    pass


def _update_npmrc(path: Path) -> bool:
    short = log_format.home_short(path)
    source = common.read_settings_text(path, newline="")
    existed = source is not None
    content = common.normalized_settings_text(source)
    # npmはBOMを先頭のキーの一部として読むため、残さない。 pyfltr: allow-comment(外部制約)
    new_content = _LEGACY_NPMRC_PATTERN.sub("", content.removeprefix("\ufeff"))
    if _NPM_PATTERN.search(new_content):
        new_content = _NPM_PATTERN.sub(_NPM_LINE, new_content)
    else:
        suffix = "" if new_content.endswith("\n") or new_content == "" else "\n"
        new_content = new_content + suffix + _NPM_LINE + "\n"
    if new_content == content:
        logger.info(log_format.format_status(short, f"{_NPM_LINE} は既に設定済み"))
        return False
    if not common.write_settings_text(path, new_content.replace("\n", os.linesep), source=source, tag=short):
        raise OSError(f"{short} の書き込みに失敗")
    if existed:
        logger.info(log_format.format_status(short, f"{_NPM_LINE} を設定しました"))
    else:
        # 「作成し」の目的語をファイルにするため`<対象>: <状態>`の形を使わず、字下げだけを`format_status`とそろえる。
        # pyfltr: allow-comment(判断の理由)
        logger.info(f"    {short} を作成し {_NPM_LINE} を設定しました")
    return True


def _update_pnpm_global() -> bool:
    """`pnpm config set`の終了コードからは変更の有無を判定できないため、事前に現在値を取得して比べる。
    pyfltr: allow-comment(外部制約)
    """
    pnpm = shutil.which("pnpm")
    if pnpm is None:
        logger.info(
            log_format.format_status("pnpm", "未検出のため公開待機の設定を省略しました。pnpm未導入のため対応不要"),
        )
        return False
    current = common.run_subprocess(
        [pnpm, "config", "get", "--location", "global", _PNPM_KEY], timeout=_PNPM_TIMEOUT, tag="pnpm"
    )
    if current is None or current.returncode != 0:
        detail = common.format_cli_error(current)
        if "No version is set for shim: pnpm" in detail:
            logger.info(
                log_format.format_status(
                    "pnpm", "mise shimが実体を解決できないため公開待機の設定を省略しました。pnpm未導入のため対応不要"
                )
            )
            return False
        raise _PnpmConfigError(f"pnpmの{_PNPM_KEY} の取得に失敗しました: {detail}")

    lines = current.stdout.strip().splitlines()
    if lines and lines[-1].strip() == _PNPM_VALUE:
        logger.info(log_format.format_status("pnpm", f"{_PNPM_KEY}={_PNPM_VALUE} は既に設定済み"))
        return False
    result = common.run_subprocess(
        [pnpm, "config", "set", "--location", "global", _PNPM_KEY, _PNPM_VALUE], timeout=_PNPM_TIMEOUT, tag="pnpm"
    )
    if result is None or result.returncode != 0:
        raise _PnpmConfigError(f"pnpmの{_PNPM_KEY} の設定に失敗しました: {common.format_cli_error(result)}")
    logger.info(
        log_format.format_status("pnpm", f"グローバル設定へ {_PNPM_KEY}={_PNPM_VALUE} を設定しました"),
    )
    return True
