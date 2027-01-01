import json
from pathlib import Path

from pytools._internal import common, log_format, post_apply_outcome


def run(*, home: Path | None = None, dotfiles_root: Path | None = None) -> post_apply_outcome.PostApplyOutcome:
    root = dotfiles_root if dotfiles_root is not None else common.find_dotfiles_root()
    if root is None:
        return post_apply_outcome.PostApplyOutcome(
            failure="dotfilesの作業ツリーを解決できない",
            next_action="dotfilesの作業ツリーで dotfiles-post-apply を再実行してください。",
        )
    settings_path = (home if home is not None else Path.home()) / ".gemini" / "settings.json"
    managed = json.loads((root / "share/gemini_settings_json_managed.json").read_text(encoding="utf-8"))
    changed = common.apply_managed_settings(settings_path, managed)
    if changed is None:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"{log_format.home_short(settings_path)} の書き込みに失敗",
            next_action=f"{settings_path} と親ディレクトリの書込権限を確認し、dotfiles-post-apply を再実行してください。",
        )
    return post_apply_outcome.PostApplyOutcome(changed=changed)
