"""スーパーバイザーの外部操作の型、伝言の配送の定数、永続状態。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import pathlib
import uuid
from collections.abc import Iterable, Mapping
from typing import Any, Literal, Protocol

from agent_toolkit._atk.loop import state_file
from agent_toolkit._common import service_load

KEPT_HEADING = "## 有効なユーザーの指示"
"""続けて守る指示（`tell --keep`）をスーパーバイザーが書く契約の節。オーケストレーターは書き換えない。  pyfltr: allow-comment"""
DIRECTIVE_HEADING = "## 有効なオーケストレーターの判断"
"""前任までのオーケストレーターが`judgment directive`で残した判断をスーパーバイザーが書く契約の節。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Launch:
    state: str
    session_id: str | None = None
    detail: str = ""


@dataclasses.dataclass(frozen=True)
class SessionInfo:
    status: str | None  # Noneはagents_serverが会話を知らない  # pyfltr: allow-comment
    tokens: float | None = None
    window: float | None = None
    usage_limited: bool = False
    resets_at: float | None = None
    started_at: str | None = None
    """今のturnを始めた時刻（`atk agents show`の`started_at`）。新しいturnが始まったかの判定に使う。  pyfltr: allow-comment"""
    result_held: bool = False
    """モデルのturnは終わり、バックグラウンドの処理か子の終了を待って結果を保留している（`atk agents show`の`result_held`）。

    この間の送信はagents_serverが`reply`として受け付けるので、turnの区切りと同じく伝言を送る。  pyfltr: allow-comment
    """


_USAGE_LIMIT_MARKERS = ("usagelimit", "usage_limit", "usage limit", "hit your limit")


def usage_limit(value: Mapping[str, Any]) -> tuple[bool, float | None]:
    """`atk agents show`の結果から、利用上限による失敗かと、分かれば解除予定時刻（epoch秒）を返す。

    agents_serverは利用上限を`api_error`（`type: usage_limit`か`http_status: 429`、`resets_at`）と、
    終了の`error`（Claudeの`usageLimit`・`apiErrorStatus: 429`、Codexの`codexErrorInfo: usageLimitExceeded`）に残す。
    待つ種類の上限ならagents_server自身が待つので、ここに届くのは待たない種類（週次の上限など）の失敗である。
    pyfltr: allow-comment
    """
    found: list[float] = []
    limited = False

    def visit(node: object) -> None:
        nonlocal limited
        if isinstance(node, Mapping):
            for key, item in node.items():
                if key in ("resets_at", "resetsAt", "retry_at") and isinstance(item, str):
                    with contextlib.suppress(ValueError):
                        stamp = datetime.datetime.fromisoformat(item)
                        if stamp.tzinfo is not None:
                            found.append(stamp.timestamp())
                if (
                    key == "usageLimit"
                    or (key in ("http_status", "apiErrorStatus") and item == 429)
                    or (key == "type" and item == "usage_limit")
                ):
                    limited = True
                visit(item)
        elif isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, str) and any(marker in node.casefold() for marker in _USAGE_LIMIT_MARKERS):
            limited = True

    visit({key: value.get(key) for key in ("api_error", "error")})
    return limited, (max(found) if limited and found else None)


class Operations(Protocol):
    """スーパーバイザーが外部（agents_server）へ行う操作。試験では偽物に差し替える。  pyfltr: allow-comment"""

    def start(self, key: str, arguments: Mapping[str, Any]) -> Launch: ...
    def stop(self, session_id: str) -> None: ...
    def info(self, session_id: str) -> SessionInfo: ...
    def send(self, session_id: str, text: str) -> str | None: ...
    def journal(self) -> Iterable[Mapping[str, Any]]: ...
    def urgent(self) -> Iterable[str] | None:
        """着手前（inbox・processing）で`priority: urgent`のWIのファイル名。読めなければNone。  pyfltr: allow-comment"""

    def notify(self, title: str) -> None: ...
    def read_service_load(self) -> service_load.Snapshot | None: ...
    def registered_lanes(self) -> set[str] | None:
        """レーンの登録にある割当識別子。登録を読めなければNone。  pyfltr: allow-comment"""

    def integration_queue(self) -> list[tuple[str, str, list[str]]]:
        """スーパーバイザーが所有するレーンのうち、同じ取り込み先で統合を待つレーンが2本以上ある組。

        各組は（リポジトリ、統合先branch、統合準備を報告した順のレーン識別子）。  pyfltr: allow-comment
        """
        ...


Outcome = Literal["continue", "stop"]

DELIVERED = frozenset({"reply_started", "steered", "reply_duplicate"})
"""agents_serverが本文をオーケストレーターへ渡したと確定した配送の結果。  pyfltr: allow-comment"""
UNDELIVERABLE = frozenset({"reply_handoff_required", "reply_ambiguous", "reply_failed"})
"""このオーケストレーターへは届けられない（成否を照合できない）配送の結果。後任へ同じ項目を送る。  pyfltr: allow-comment"""
UNRESUMABLE = "unresumable"
"""送信先の会話の記録が無く、どの送信でも再開できない送信の結果。後任へ同じ項目を送る。  pyfltr: allow-comment"""
SEND_FAILED = "send_failed"
"""送信が失敗した結果。一時的な失敗を含むので、`SEND_FAILURE_LIMIT_SECONDS`続いた時だけ交代する。  pyfltr: allow-comment"""
SEND_FAILURE_LIMIT_SECONDS = 900
"""送信の失敗がこの時間続いたら、再開できないとみなして交代する。  pyfltr: allow-comment

起動枠の待ち、配送の成否の未確定、再開の競合は送信の上限（120秒）の数回分で解ける。
"""
LAUNCH_TIMEOUT_SECONDS = 600
"""起動の結果がこの時間確定しなければ失敗とみなし、次の試行へ進む。  pyfltr: allow-comment

後で現れたオーケストレーターは止める。
"""
DELIVERY_DEADLINE_SECONDS = 600
"""届けるべき項目の最古がこの時間を超えたら、オーケストレーターのモデルのturnの途中でも送る。  pyfltr: allow-comment

ユーザーの伝言と急ぎのWIを待たせる上限で、監査の間隔（1時間）より十分短くする。
turnの途中への割り込み（1通にまとめる利点を捨てる）は、この上限を超えた時に限る。
監査役は同じ値を超えた滞留を起こしの途絶と判定する（`process-loop-audit`の役割文書）。
"""
IN_TURN_RETRY_SECONDS = 60
"""turnの途中か保留中に送れなかった時、同じ会話へ送り直すまでの間隔。  pyfltr: allow-comment

交代はturnの区切りの判定に任せる。
"""


def deliverable(item: Mapping[str, Any]) -> bool:
    """届けるべき項目か。伝言の無い監査結果（`quiet`）はそれだけでは起こさないので除く。  pyfltr: allow-comment"""
    return not ("audit" in item and item.get("quiet"))


AUDIT_INTERVAL_SECONDS = 3600
"""監査役を起動する間隔。前回の監査の起動から数える。  pyfltr: allow-comment"""
AUDIT_TIMEOUT_SECONDS = 3600
"""監査役のturnがこの時間終わらなければ破棄し、次の間隔で起動し直す。  pyfltr: allow-comment"""
AUDIT_ROLE = "process-loop-audit"
AUDIT_LABEL = "監査役"
AUDIT_DIRECTORY = "audit"
AUDIT_LAST = "last.md"
AUDIT_LINE_FINDINGS = (
    "監査役（スーパーバイザーが1時間ごとに起動する独立した会話）の伝言。"
    "各項目を処置するか、処置しない理由をturnの出力に残す（次の監査役が確かめる）。"
)
AUDIT_LINE_QUIET = "監査役（スーパーバイザーが1時間ごとに起動する独立した会話）の結果。伝言は無い。"
"""process-loop画面は`伝言は無い。`の有無で、監査の伝言の有無を見分ける（`static/process_loop.js`）。  pyfltr: allow-comment"""
AUDIT_NOTHING = "オーケストレーターへの伝言: なし"
"""監査役の返却がこの行を持てば、それだけではオーケストレーターを起こさず、次の起こしに添える。  pyfltr: allow-comment"""


@dataclasses.dataclass
class State:
    """スーパーバイザーの永続状態。受付のファイルは内容をここへ書いてから移し、項目は配送が確定してから消す。

    配送は少なくとも1回で、重複はありうる。項目は安定したID（待機記録の連番、受付ファイル名）を持ち、
    オーケストレーターは処理済みのIDを無視する。  pyfltr: allow-comment
    """

    supervisor_id: str
    orchestrator: str | None = None
    generation: int = 0
    launch_attempt: int = 0
    launch_since: float | None = None
    abandoned: list[str] = dataclasses.field(default_factory=list)
    distribution: str = ""
    ingested: int = 0
    pending: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    last_wake_at: float = 0.0
    token_notice: bool = False
    orchestrators: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    pending_handoff: dict[str, str] | None = None
    rotation_notice: dict[str, str] | None = None
    failures: list[float] = dataclasses.field(default_factory=list)
    failure_pause_until: float | None = None
    """停止の上限に達した時、オーケストレーターの起動を休む期限。  pyfltr: allow-comment"""
    service_scope: str | None = None
    """会話の状態を持つagents_serverの管理領域（`AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE`の値）。Noneは未記録。pyfltr: allow-comment

    スーパーバイザーの会話ID（`supervisor_id`）の配下の状態はこの領域の管理サービスが持つ。
    コードの位置（作業ツリー、公開中の配布物）が変わっても領域を変えないよう、最初に記録した値を使い続ける（`runner.py`）。
    """
    urgent_seen: list[str] = dataclasses.field(default_factory=list)
    urgent_seq: int = 0
    distribution_seen: str | None = None
    """採用済みと異なる配布物の値のうち最後に見たもの。Noneは不一致が無い。  pyfltr: allow-comment"""
    distribution_first_at: float | None = None
    distribution_changed_at: float | None = None
    usage_limit_until: float | None = None
    """オーケストレーターが利用上限で失敗した時、後任を起動せずに待つ期限。  pyfltr: allow-comment"""
    periodic_sent: dict[str, float] = dataclasses.field(default_factory=dict)
    """定期の仕事ごとに、期日の行を最後に届けた時刻。単独で起こし直す間隔の判定に使う。  pyfltr: allow-comment"""
    load_seen: dict[str, int] = dataclasses.field(default_factory=dict)
    periodic_origin: float | None = None
    """定期の仕事の期日を、記録も配送も無い時に数える起点（最初のオーケストレーターの起動）。  pyfltr: allow-comment

    `orchestrators`を刈り込んでも変わらないよう、専用の値に持つ。
    """
    orchestrators_pruned_until: float | None = None
    """`orchestrators`を刈り込んだ境界。残る最古の世代の起動時刻で、これより前の世代は記録に無い。  pyfltr: allow-comment"""
    kept: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    """届けた続けて守る指示（`tell --keep`）。  pyfltr: allow-comment

    取り消しか置き換えが届くまで契約の節に書き、全ての後任へ渡す。
    """
    send_failed_since: float | None = None
    """今のオーケストレーターへの送信が失敗し続けている最初の時刻。届くか動いていると分かれば消す。  pyfltr: allow-comment"""
    legacy_scheduler_id: str | None = None
    """旧スケジューラーの記録（`process-loop/state.json`）を消す前に移した`scheduler_id`。  pyfltr: allow-comment

    消費の集計（`wi-stage-costs`）が旧スケジューラーの起動したレーンを判別するために残す。
    """
    audit_session: str | None = None
    """実行中の監査役の会話ID。turnの終了か打ち切りで破棄して空に戻す。  pyfltr: allow-comment"""
    audit_attempt: int = 0
    audit_started_at: float | None = None
    """最後に監査役の起動を始めた時刻。次の監査の期日と打ち切りの起点。  pyfltr: allow-comment"""
    audit_launching: bool = False
    audit_ended: bool = False
    audit_abandoned: dict[str, float] = dataclasses.field(default_factory=dict)
    """結果が確定しないまま見限った監査役の起動の鍵と、見限った時刻。後から現れた会話を破棄する。  pyfltr: allow-comment"""
    audit_discarded: list[str] = dataclasses.field(default_factory=list)
    """見限った起動から後で現れて破棄した監査役の会話。そのturn終了を担当の終了として転送しない。  pyfltr: allow-comment"""
    in_turn_retry_at: float | None = None
    """turnの途中か保留中の送信が届かなかった時、次に送り直してよい時刻。  pyfltr: allow-comment"""
    wake_unconfirmed: dict[str, Any] | None = None
    """配送を確定できなかった起こし。送った会話、送る前のturnの開始時刻、結果、同じ会話で続いた回数。  pyfltr: allow-comment

    次の点検で新しいturnが始まっていなければ、再開が失敗したと判定する。
    """


def load(directory: pathlib.Path) -> State:
    raw = state_file.read(directory)
    if raw is None or not isinstance(raw.get("supervisor_id"), str):
        return State(supervisor_id=str(uuid.uuid4()))
    fields = {field.name for field in dataclasses.fields(State)}
    return State(**{key: value for key, value in raw.items() if key in fields})
