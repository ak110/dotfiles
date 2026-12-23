"""WinGetで導入したパッケージの更新を、失敗しても後続の処理を止めずに行う。  pyfltr: allow-comment"""

import logging
from collections.abc import Callable

from pytools._internal import common, log_format

logger = logging.getLogger(__name__)

UPGRADE_TIMEOUT = 600

# 適用できる更新がない時の終了コード（APPINSTALLER_CLI_ERROR_UPDATE_NOT_APPLICABLE）。  pyfltr: allow-comment
# Windowsでは符号なしの値で返るが、符号付きで返る実行系にも対応する。  pyfltr: allow-comment
_UPDATE_NOT_APPLICABLE = frozenset({0x8A15002B, 0x8A15002B - (1 << 32)})


def upgrade_command(package: str) -> str:
    return f"winget upgrade --id {package} --exact"


def upgrade(package: str, *, tag: str, label: str, failure_hint: Callable[[str], str | None] = lambda _output: None) -> bool:
    """`winget upgrade`でパッケージを更新し、更新した時だけTrueを返す。  pyfltr: allow-comment

    適用できる更新がない場合は更新なしとして扱い、その他の失敗は警告して後続ステップを継続する。
    `failure_hint`は、失敗した時の出力から、手動の実行の代わりに示す操作を返す。
    """
    manual = (
        f"`{upgrade_command(package)}`を手動実行する。"
        "手動でも失敗する場合は、表示されたwingetの出力に従ってWinGetの状態を確かめる"
    )
    try:
        result = common.run_subprocess(
            [
                *upgrade_command(package).split(),
                "--accept-package-agreements",
                "--accept-source-agreements",
                "--disable-interactivity",
            ],
            timeout=UPGRADE_TIMEOUT,
            tag=tag,
        )
    except common.DeadlineError:
        raise
    except Exception as error:  # noqa: BLE001  # 更新失敗で後続のセットアップ全体を止めない
        logger.warning(log_format.format_status(tag, f"`winget upgrade` に失敗（処理は継続した）: {error}。{manual}"))
        return False
    if result is None:
        logger.warning(
            log_format.format_status(tag, f"`winget upgrade` がタイムアウトまたは例外で中断（処理は継続した）。{manual}"),
        )
        return False
    if result.returncode in _UPDATE_NOT_APPLICABLE:
        logger.info(log_format.format_status(tag, f"WinGetで適用できる更新が無いため導入済みの{label}を使う"))
        return False
    if result.returncode != 0:
        output = common.format_cli_error(result)
        logger.warning(
            log_format.format_status(
                tag, f"`winget upgrade` に失敗（処理は継続した）。{failure_hint(output) or manual}\n{output}"
            ),
        )
        return False
    logger.info(log_format.format_status(tag, f"`winget upgrade` で{label}を更新しました"))
    return True
