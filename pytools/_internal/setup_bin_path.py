import logging
from pathlib import Path, PureWindowsPath

from pytools._internal import common, log_format, post_apply_outcome, winutils

logger = logging.getLogger(__name__)

_USERPROFILE = "%USERPROFILE%"


def _bin_entries(dotfiles_root: Path | None, home: Path) -> tuple[str, ...]:
    r"""絶対パスへ展開して登録すると、PATH整理が`%USERPROFILE%`形式へ戻し、次の登録が再び追記する往復を起こす。
    pyfltr: allow-comment(判断の理由)
    """
    entries: list[str] = []
    if dotfiles_root is not None:
        try:
            base = "\\".join((_USERPROFILE, *dotfiles_root.relative_to(home).parts))
        except ValueError:
            base = str(PureWindowsPath(dotfiles_root))
        entries.extend((f"{base}\\bin", f"{base}\\agent-toolkit\\scripts"))
    entries.append(f"{_USERPROFILE}\\.local\\bin")
    return tuple(entries)


def run() -> post_apply_outcome.PostApplyOutcome:
    any_appended = False
    failures: list[str] = []
    for entry in _bin_entries(common.find_dotfiles_root(), Path.home()):
        try:
            appended = winutils.append_user_path(entry)
        except OSError as e:
            failures.append(f"{entry} の登録に失敗: {e}")
            continue
        if appended:
            logger.info(log_format.format_status("bin PATH", f"ユーザー PATH に追記: {entry}"))
            any_appended = True
    if any_appended:
        winutils.broadcast_environment_change()
    return post_apply_outcome.PostApplyOutcome(
        changed=any_appended,
        failure=" / ".join(failures) or None,
        next_action="問題を解消した後に`update-dotfiles`を再実行する。" if failures else None,
    )
