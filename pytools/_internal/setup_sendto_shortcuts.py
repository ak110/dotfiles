import dataclasses
import logging
import os
import pathlib

from pytools._internal import log_format, post_apply_outcome, windows_shortcut

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class _Shortcut:
    lnk_name: str

    target_relative: pathlib.PurePath


_SHORTCUTS: list[_Shortcut] = [
    _Shortcut(
        lnk_name="TouchFile.lnk",
        target_relative=pathlib.PurePath(".local") / "bin" / "touch-file.exe",
    ),
]


def run() -> post_apply_outcome.PostApplyOutcome:
    sendto_dir = _sendto_dir()
    if not sendto_dir.is_dir():
        logger.info(
            log_format.format_status(
                "SendTo",
                f"配置先が存在しません: {sendto_dir}。このWindowsフォルダーが無い環境では対応不要",
            ),
        )
        return post_apply_outcome.PostApplyOutcome()

    changed = False
    failures: list[str] = []
    home = pathlib.Path.home()
    for shortcut in _SHORTCUTS:
        target = home / shortcut.target_relative
        lnk = sendto_dir / shortcut.lnk_name
        if not target.is_file():
            logger.warning(
                log_format.format_status(
                    "SendTo",
                    f"ターゲット未配置のためスキップ: {target}。`update-dotfiles`を再実行してpytoolsを導入する",
                ),
                extra=log_format.SHOW,
            )
            continue
        try:
            if windows_shortcut.ensure(lnk, str(target), tag="SendTo"):
                logger.info(log_format.format_status("SendTo", f"ショートカット配置: {lnk}"))
                changed = True
        except OSError as error:
            failures.append(str(error))
    return post_apply_outcome.PostApplyOutcome(
        changed=changed,
        failure=" / ".join(failures) or None,
        next_action="問題を解消した後に`update-dotfiles`を再実行する。" if failures else None,
    )


def _sendto_dir() -> pathlib.Path:
    appdata = os.environ.get("APPDATA")
    base = pathlib.Path(appdata) if appdata else pathlib.Path.home() / "AppData" / "Roaming"
    return base / "Microsoft" / "Windows" / "SendTo"
