import copy
import json
import logging
from pathlib import Path

from pytools._internal import common, log_format, post_apply_outcome

logger = logging.getLogger(__name__)


def run(*, home: Path | None = None, dotfiles_root: Path | None = None) -> post_apply_outcome.PostApplyOutcome:
    root = dotfiles_root if dotfiles_root is not None else common.find_dotfiles_root()
    if root is None:
        return post_apply_outcome.PostApplyOutcome(
            failure="dotfilesの作業ツリーを解決できない",
            next_action="dotfilesの作業ツリーで dotfiles-post-apply を再実行してください。",
        )
    settings_path = (home if home is not None else Path.home()) / ".gemini" / "settings.json"
    managed = json.loads((root / "share/gemini_settings_json_managed.json").read_text(encoding="utf-8"))
    source, data = common.read_settings(settings_path)
    original = copy.deepcopy(data)

    for section, values in managed.items():
        if isinstance(values, dict) and isinstance(data.get(section), dict):
            data[section].update(values)
        else:
            data[section] = values
    short = log_format.home_short(settings_path)
    if common.json_values_equal(data, original):
        logger.info(log_format.format_status(short, "変更なし"))
        return post_apply_outcome.PostApplyOutcome()
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    if not common.write_settings_hybrid(settings_path, original, data, source=source, preserve_bom=True, tag=short):
        return post_apply_outcome.PostApplyOutcome(
            failure=f"{short} の書き込みに失敗",
            next_action=f"{settings_path} と親ディレクトリの書込権限を確認し、dotfiles-post-apply を再実行してください。",
        )
    logger.info(log_format.format_status(short, "更新しました"))
    return post_apply_outcome.PostApplyOutcome(changed=True)
