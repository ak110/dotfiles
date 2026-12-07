"""`atk config`に平文で残る資格情報を、旧版の読み手が残っていなければ難読化した形へ移す。  pyfltr: allow-comment

旧版の読み手が残る間は移さず、次の更新の適用で再び試す。
"""

import logging

from agent_toolkit._atk import config_settings
from agent_toolkit._common import dotfiles_mode, windows_security

from pytools._internal import log_format, post_apply_outcome

logger = logging.getLogger(__name__)


def run() -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal() or windows_security.is_elevated_above_user_processes():
        return post_apply_outcome.PostApplyOutcome()
    if not config_settings.obfuscate_stored_secrets():
        return post_apply_outcome.PostApplyOutcome()
    logger.info(log_format.format_status("atk config", "資格情報を難読化した形で保存し直した"), extra=log_format.SHOW)
    return post_apply_outcome.PostApplyOutcome(changed=True)
