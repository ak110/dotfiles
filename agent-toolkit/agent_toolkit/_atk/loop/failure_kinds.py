import dataclasses
import socket

from agent_toolkit._atk.loop.supervisor_records import (
    FAILURE_NOTICE_SECONDS,
    FAILURE_PAUSE_SECONDS,
    FAILURE_WINDOW_SECONDS,
    LAUNCH_TIMEOUT_SECONDS,
)
from agent_toolkit._atk.loop_state.service import LOGS_COMMAND

LAUNCH = "launch"
LAUNCH_QUERY = "launch_query"
"""成否が分からないため試行番号を進めず、次の点検で同じ起動を照会する。 pyfltr: allow-comment(判断の理由)"""
LAUNCH_WITHDRAW = "launch_withdraw"
LAUNCH_RETIRE = "launch_retire"
STOPS = "stops"
INFO = "info"
SEND = "send"
VACANCY = "vacancy"
AUDIT_QUERY = "audit_query"
STEP = "step"
STATE = "state"

_READ_THE_LOG = f"`{LOGS_COMMAND}`（前景で起動した時は起動元の端末）で"
_CHECK_THE_AGENTS = (
    "失敗の理由がディスクの空きや権限なら、それを直してください。"
    "ほかの理由なら、状態ディレクトリの`agents-runner/runner.log`を確かめてください。"
)


@dataclasses.dataclass(frozen=True)
class Kind:
    label: str
    impact: str
    action: str = _CHECK_THE_AGENTS
    halts: bool = True
    stale_after: float = FAILURE_NOTICE_SECONDS + LAUNCH_TIMEOUT_SECONDS

    def title(self, minutes: int) -> str:
        """一覧の題名の欄（幅393px）で切れても、種類と失敗が見える順に並べる。 pyfltr: allow-comment(判断の理由)"""
        return f"{self.label}に失敗し続けている（{socket.gethostname()}のprocess-loop、{minutes}分）"


KINDS = {
    LAUNCH: Kind(
        "オーケストレーターの起動",
        "オーケストレーターを起動できないため、WIの処理が止まっているか、交代が遅れています。",
        f"{_READ_THE_LOG}、起動できないエンジンを確かめてください。認証の失敗なら、再ログインしてください。",
        stale_after=FAILURE_WINDOW_SECONDS + FAILURE_PAUSE_SECONDS,
    ),
    LAUNCH_QUERY: Kind("起動の結果の照会", "オーケストレーターの起動の結果を確かめられないため、WIの処理が止まっています。"),
    LAUNCH_WITHDRAW: Kind(
        "起動の取り下げ", "始まらない起動を取り下げられず、次のオーケストレーターを起動できないため、WIの処理が進みません。"
    ),
    LAUNCH_RETIRE: Kind(
        "以前の起動の後始末", "WIの処理は続いていますが、前のバージョンが残した起動を片付けられていません。", halts=False
    ),
    STOPS: Kind(
        "オーケストレーターの継続",
        "オーケストレーターが起動しても止まるため、WIの処理が進んでいません。",
        f"{_READ_THE_LOG}、止まった理由を確かめてください。",
        stale_after=2 * (FAILURE_WINDOW_SECONDS + FAILURE_PAUSE_SECONDS),
    ),
    INFO: Kind(
        "オーケストレーターの照会",
        "オーケストレーターの状態を確かめられず、担当の結果や伝言を渡せないため、WIの処理が進みません。",
    ),
    SEND: Kind("オーケストレーターへの送信", "オーケストレーターへ担当の結果や伝言を渡せないため、WIの処理が進みません。"),
    VACANCY: Kind(
        "担当の空きの確認",
        "WIの処理は続いていますが、担当の空きが出ても、次の着手が遅れることがあります。",
        "失敗の理由に出ている、agent-toolkitの設定ファイルか担当のDBを直してください。",
        halts=False,
    ),
    AUDIT_QUERY: Kind("監査役の起動の照会", "WIの処理は続いていますが、監査役による定期の点検ができていません。", halts=False),
    STEP: Kind(
        "スーパーバイザーの点検",
        "巡回の点検が途中で終わるため、担当の結果や伝言が届かず、WIの処理が進まないことがあります。",
        f"{_READ_THE_LOG}、例外の内容を確かめてください。",
    ),
    STATE: Kind(
        "巡回の状態の読み書き",
        "巡回の状態のファイルを読み書きできないため、WIの処理が止まっています。",
        "ディスクの空き容量と、失敗の理由に出ているファイルの権限を確かめてください。",
    ),
}
