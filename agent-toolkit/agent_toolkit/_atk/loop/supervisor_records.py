"""スーパーバイザーの外部操作の型、伝言の配送の定数、永続状態。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import json
import pathlib
import re
import sys
import time
import uuid
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, Required, TypedDict

from agent_toolkit._atk import candidate_exclusions
from agent_toolkit._atk.loop import place_status, state_file
from agent_toolkit._atk.loop.merge_wait import History as MergeWaitHistory
from agent_toolkit._atk.loop.merge_wait import Observation as MergeWaitObservation
from agent_toolkit._atk.loop.neglect import History as NeglectHistory
from agent_toolkit._atk.loop.neglect import Observation as NeglectObservation
from agent_toolkit._common import claude_quota_guard, quota_failure
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt, redact_diagnostic_values

if TYPE_CHECKING:
    from agent_toolkit._atk.loop import launches

KEPT_HEADING = "## 有効なユーザーの指示"
"""続けて守る指示（`tell --keep`）をスーパーバイザーが書く契約の節。オーケストレーターは書き換えない。  pyfltr: allow-comment"""
LANE_REASON_HEADING = "## この場所の段取り"
"""前任のオーケストレーターが`judgment lane-reason`で残した段取りをスーパーバイザーが書く契約の節。  pyfltr: allow-comment"""


_RELEASE_RETRY_SECONDS = 60.0
"""解除の見込みがすぐでも、起動を試し直すまでに空ける間隔。  pyfltr: allow-comment"""


ERROR_EXCERPT_CHARS = 600
ACTIVE_STATUSES = frozenset({"pending", "starting", "running"})
"""担当がturnを始める前か途中である状態。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Launch:
    state: launches.State
    session_id: str | None = None
    detail: str = ""
    failure: Mapping[str, Any] | None = None
    """起動候補が残らず起動できなかった時の構造（`start_status`の`start_failure`）。他の失敗ではNone。  pyfltr: allow-comment

    `kind`（`no_candidates`、`quota_exhausted`、`unavailable`）と、候補ごとの`excluded`（`engine`、`reason`など）を持つ。
    """


@dataclasses.dataclass(frozen=True)
class SessionInfo:
    status: str | None  # Noneはagents_serverが会話を知らない  # pyfltr: allow-comment
    tokens: float | None = None
    window: float | None = None
    quota: quota_failure.Failure | None = None
    """失敗が利用上限・残高不足によるものなら、その判定（`quota`で読む）。  pyfltr: allow-comment"""
    started_at: str | None = None
    """今のturnを始めた時刻（`atk agents show`の`started_at`）。新しいturnが始まったかの判定に使う。  pyfltr: allow-comment"""
    result_held: bool = False
    """モデルのturnは終わり、バックグラウンドの処理か子の終了を待って結果を保留している（`atk agents show`の`result_held`）。

    この間の送信はagents_serverが`reply`として受け付けるので、turnの区切りと同じく伝言を送る。  pyfltr: allow-comment
    """
    engine: str | None = None
    """会話のengine（`atk agents show`の`engine`）。待機記録から読んだ判定に、拒否されたengineを補う。  pyfltr: allow-comment"""
    connection: str | None = None
    """turnを終えた会話が使った接続の種別（`payg`、`subscription`など）。分からなければNone。  pyfltr: allow-comment"""
    authentication_failed: bool = False
    """失敗が認証・権限の不受理によると分かっている。ユーザーの操作が要る。  pyfltr: allow-comment"""
    error: str = ""
    """失敗のエラー本文の、伏せてから切り詰めた抜粋（`error_excerpt`）。  pyfltr: allow-comment"""


def quota(value: Mapping[str, Any]) -> quota_failure.Failure | None:
    """`atk agents show`の結果から、利用上限・残高不足による失敗の判定を返す。  pyfltr: allow-comment

    agents_serverは失敗で終わったsessionの判定を、結果の回収の後も`quota_failure`に出す。
    その欄のない応答（結果の回収後と解放後の登録簿の行）は、`error`を同じ分類で読む。
    待つかどうかは失敗の時点に生成側が接続のアカウントの設定で確定した`waits`に従い、ここでは設定を読み直さない。
    """
    engine = value.get("engine") if isinstance(value.get("engine"), str) else None
    failure = quota_failure.from_public(value.get("quota_failure"))
    if failure is None:
        failure = quota_failure.classify(value.get("error"), engine=engine)
    if failure is None and value.get("status") == "running":
        failure = _usage_wait(value.get("api_error"), engine)
    if failure is not None and failure.engine is None and engine is not None:
        failure = dataclasses.replace(failure, engine=engine)
    return failure


def error_excerpt(value: Mapping[str, Any]) -> str:
    """`atk agents show`の結果の`error`から、交代の理由へ載せる1行の抜粋を作る。  pyfltr: allow-comment"""
    error = redact_diagnostic_values(value.get("error"))
    if not error:
        return ""
    if isinstance(error, Mapping):
        # 診断ログの所在は本文ではなく、抜粋の長さを使い切るため除く。  # pyfltr: allow-comment
        rest = {key: item for key, item in error.items() if key not in ("message", "diagnostics") and item}
        parts = [str(error.get("message") or ""), json.dumps(rest, ensure_ascii=False) if rest else ""]
        text = " ".join(filter(None, parts))
    else:
        text = str(error)
    return diagnostic_excerpt(text, prefix_chars=ERROR_EXCERPT_CHARS, collapse_whitespace=True).strip()


def authentication_failed(value: Mapping[str, Any]) -> bool:
    """`atk agents show`の結果が、認証の失敗で終わった会話を示すか。  pyfltr: allow-comment"""
    return quota_failure.is_authentication(value.get("quota_failure")) or (
        value.get("status") == "failed" and quota_failure.authentication(value.get("error"))
    )


def _usage_wait(error: object, engine: str | None) -> quota_failure.Failure | None:
    """実行中の会話の解除待ち（`api_error`の`usage_limit`）を、待つ利用上限の判定として読む。  pyfltr: allow-comment

    agents_serverは解除待ちの間、会話を`running`のまま保ち、`error`と`quota_failure`を出さない。
    """
    if not isinstance(error, Mapping) or error.get("type") != quota_failure.USAGE_LIMIT:
        return None
    limit_type, resets_at = error.get("limit_type"), error.get("resets_at")
    return quota_failure.Failure(
        quota_failure.USAGE_LIMIT,
        waits=True,
        limit_type=limit_type if isinstance(limit_type, str) else None,
        resets_at=resets_at if isinstance(resets_at, str) else None,
        engine=engine,
    )


@dataclasses.dataclass(frozen=True)
class _LaunchExclusion:
    engine: str
    reason: str
    resets_at: object
    quota: bool


def _launch_exclusions(launch: Launch) -> Iterable[_LaunchExclusion]:
    for item in (launch.failure or {}).get("excluded") or ():
        if not isinstance(item, Mapping):
            continue
        engine = item.get("engine")
        if isinstance(engine, str):
            reason = str(item.get("reason") or "")
            yield _LaunchExclusion(engine, reason, item.get("resets_at"), candidate_exclusions.quota_exclusion(engine, reason))


def launch_failure_reason(launch: Launch, excluded: Iterable[str] = ()) -> str:
    """起動の不成立を、同じ失敗が続くかの照合に使う短い理由にする。  pyfltr: allow-comment

    利用枠で外れた候補と呼出元が外した候補は除き、それ以外の理由で外れたengineごとに`engine: 理由`を並べる。
    試行ごとに変わる数字は照合を途切れさせるため`#`へ畳む。候補の内訳がなければ要求の状態を返す。
    """
    skipped = set(excluded)
    other: dict[str, str] = {}
    for item in _launch_exclusions(launch):
        if item.engine not in skipped and not item.quota:
            other.setdefault(item.engine, item.reason.splitlines()[0] if item.reason else "理由なし")
    return "; ".join(f"{engine}: {re.sub(r'[0-9]+', '#', reason)}" for engine, reason in sorted(other.items())) or launch.state


def launch_failure_auth(launch: Launch, excluded: Iterable[str] = ()) -> dict[str, Any]:
    """起動の不成立の原因が認証の失敗かを、数字置換前の生の除外理由から分類する。  pyfltr: allow-comment"""
    skipped = set(excluded)
    auth_engines: set[str] = set()
    other_found = False
    for item in _launch_exclusions(launch):
        if item.engine in skipped or item.quota:
            continue
        if quota_failure.authentication_reason(item.reason):
            auth_engines.add(item.engine)
        else:
            other_found = True
    if not auth_engines:
        return {"kind": "none", "engines": []}
    return {"kind": "mixed" if other_found else "all", "engines": sorted(auth_engines)}


def stops_failure_auth(state: State) -> dict[str, Any]:
    """休止に入る時に数えた停止のうち、認証の失敗が占める割合を分類する。  pyfltr: allow-comment"""
    if not state.failures or not state.auth_stops:
        return {"kind": "none", "engines": []}
    engines = sorted({str(engine) for _, engine in state.auth_stops if engine})
    kind = "all" if len(state.auth_stops) >= len(state.failures) else "mixed"
    return {"kind": kind, "engines": engines}


def caller_exclusions_only(launch: Launch, skipped: Iterable[str]) -> bool:
    """起動を試す候補が呼出元の除外だけで無くなったか。  pyfltr: allow-comment"""
    excluded = set(skipped)
    reported = {item.engine for item in _launch_exclusions(launch)}
    return (launch.failure or {}).get("kind") == "no_candidates" and bool(reported) and reported <= excluded


def launch_quota(launch: Launch, excluded: Iterable[str]) -> tuple[bool, set[str]]:
    """起動の不成立が利用上限・残高不足によるかと、新たに利用枠で外れたengineを返す。  pyfltr: allow-comment

    候補が残らない（`no_candidates`）ときは、呼出元が外したengine（`excluded`）を除いた各engineに、利用枠で外れた候補があれば待つ。
    試した候補がすべて使えない（`unavailable`）ときは、呼出元が外したengineを除き、利用枠以外の理由が1件でもあれば通常の失敗とする。
    試した候補がすべて利用枠で外れた（`quota_exhausted`）時は、外していないengineを新たに外す対象として返す。
    他の不成立（利用枠以外の理由を含む場合と構造のない失敗）は通常の失敗とする。
    """
    failure = launch.failure
    if failure is None or launch.state != "failed":
        return False, set()
    skipped = set(excluded)
    items = tuple(_launch_exclusions(launch))
    engines = {item.engine for item in items}
    limited = {item.engine for item in items if item.quota} - skipped
    kind = failure.get("kind")
    if kind == "no_candidates":
        return bool(engines) and engines - skipped <= limited, limited
    if kind == "unavailable":
        return bool(limited) and all(item.quota or item.engine in skipped for item in items), limited
    if kind == "quota_exhausted":
        return True, engines - skipped
    return False, set()


def launch_releases(launch: Launch, engines: Iterable[str], now: float, wait: float) -> dict[str, float]:
    """利用枠で外れた`engines`ごとに、起動を試し直す時刻を返す。  pyfltr: allow-comment

    利用枠で外れた候補のすべてが解除の時刻（`resets_at`）を持つengineは最も早い時刻、時刻のない候補があるengineは`wait`秒後とする。
    Claudeの週次枠の保護は設定の変更でも解けるため、解除の見込みが遠くても`wait`秒後には試し直す。
    """
    times: dict[str, list[float]] = {engine: [] for engine in engines}
    for item in _launch_exclusions(launch):
        if not item.quota or item.engine not in times:
            continue
        try:
            at = datetime.datetime.fromisoformat(str(item.resets_at)).timestamp()
        except ValueError:
            at = now + wait
        if at <= now or item.reason.startswith(claude_quota_guard.REASON_PREFIX):
            at = min(max(at, now + _RELEASE_RETRY_SECONDS), now + wait)
        times[item.engine].append(at)
    return {engine: min(values, default=now + wait) for engine, values in times.items()}


def claude_launch_limit(launch: Launch) -> str | None:
    """起動が断られたClaudeの枠の種類を返す。候補により違うか、種類の分からない理由があればNone。  pyfltr: allow-comment"""
    reasons = {item.reason for item in _launch_exclusions(launch) if item.engine == "claude" and item.quota}
    status, _, kind = reasons.pop().partition(":") if len(reasons) == 1 else ("", "", "")
    return kind if status == "429" and kind not in ("", "rate_limit") else None


class WakeResult(enum.StrEnum):
    ACCEPTED = "accepted"
    RETRY = "not_delivered_retry"
    HANDOFF = "not_delivered_handoff"
    UNCONFIRMED = "unconfirmed"


@dataclasses.dataclass(frozen=True)
class CommandResult:
    """コマンドで進めた定期の仕事の結果。  pyfltr: allow-comment"""

    handoff: bool
    """オーケストレーターの判断が要る。偽なら実施の記録だけで終える。  pyfltr: allow-comment"""
    text: str = ""
    urgent: bool = False
    merge_wait: MergeWaitObservation | None = None
    neglect: NeglectObservation | None = None
    queue_counts: dict[str, int | None] | None = None
    subject: str | None = None
    """渡す理由と対象を表す値。前に渡した時と同じ間は、見直しの期限まで渡さない。`None`は毎回渡す。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Remains:
    """終了待ちの場所に残る仕事（`drain_remains.collect`）。  pyfltr: allow-comment"""

    workers: int | None
    """オーケストレーター以外の動いている担当の数。照会できなければNone。  pyfltr: allow-comment"""
    working: tuple[str, ...] = ()
    """待てば終わるものと、照会できないもの。  pyfltr: allow-comment"""
    judgments: tuple[str, ...] = ()
    """オーケストレーターが処置するまで残るもの。  pyfltr: allow-comment"""


class CommandState(enum.Enum):
    RUNNING = enum.auto()
    LOST = enum.auto()
    """結果を残さずに終わった。  pyfltr: allow-comment"""


class WakeAttempt(TypedDict):
    session: str
    items: list[str]
    at: float
    periodic: dict[str, float | None]
    rotation: str | None
    cutoff: float | None
    token_notice: bool
    merge_wait_text: NotRequired[str]
    merge_wait_in_turn: NotRequired[Literal["only", "mixed"]]
    merge_wait_replayed: NotRequired[bool]
    policies: NotRequired[str]


def wake_result(delivery: str | None) -> WakeResult:
    if delivery == "reply_queued":
        # 起こしは、担当が受け取るまで受理の照会を続ける。  # pyfltr: allow-comment
        return WakeResult.UNCONFIRMED
    if delivery in DELIVERED:
        return WakeResult.ACCEPTED
    if delivery in ("reply_handoff_required", UNRESUMABLE):
        return WakeResult.HANDOFF
    if delivery == SEND_FAILED:
        return WakeResult.RETRY
    return WakeResult.UNCONFIRMED


class _StartArguments(TypedDict):
    cwd: str
    whole_contract_path: str
    label: str
    claude_quota_override: NotRequired[str]
    payg_only_engines: NotRequired[list[str]]


class OrchestratorArguments(_StartArguments):
    mode: Literal["delegate"]
    model_type: Literal["orchestrate"]
    prompt: str
    excluded_engines: NotRequired[list[str]]


class AuditArguments(_StartArguments):
    mode: Literal["task"]
    subagent_md_path: str
    extra_params: dict[str, str]


type LaunchArguments = OrchestratorArguments | AuditArguments


class Operations(Protocol):
    """スーパーバイザーが外部（agents_server）へ行う操作。試験では偽物に差し替える。  pyfltr: allow-comment"""

    def start(self, key: str, arguments: LaunchArguments) -> Launch: ...
    def stop(self, session_id: str) -> None: ...
    def info(self, session_id: str) -> SessionInfo: ...
    def send(self, session_id: str, text: str) -> str | None: ...
    def send_wake(self, session_id: str, text: str, delivery_id: str) -> WakeResult: ...
    def wake_status(self, session_id: str, delivery_id: str) -> WakeResult: ...
    def release_predecessor(self, session_id: str) -> bool: ...
    def take_over_children(self, predecessor: str) -> str | None:
        """交代したオーケストレーターの全世代の未回収の担当を引き取る。失敗したら理由を返す。  pyfltr: allow-comment"""

    def journal(self) -> Iterable[Mapping[str, Any]]: ...
    def open_failure(self, proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str: ...
    def close_failure(self, proposal: str, name: str | None) -> None: ...
    def registered_lanes(self) -> set[str] | None:
        """レーンの登録にある割当識別子。登録を読めなければNone。  pyfltr: allow-comment"""

    def audit_remotes(self) -> list[place_status.RemoteState]: ...

    def quota_pressed(self, now: float) -> bool:
        """Claudeの週次枠が、新規の起動を止めているか、リセット前に尽きる見込みか。  pyfltr: allow-comment"""
        ...

    def claude_recovered(self, limit_type: str | None, since: float) -> bool:
        """`since`に拒否されたClaudeの利用枠が、解除予定より前に回復したか。  pyfltr: allow-comment"""
        ...

    def publishing_place(self) -> bool:
        """この場所が、場所の間で1回でよい定期の仕事を担うか（`publication_scope.publishing_place`）。

        pyfltr: allow-comment
        """
        ...

    def start_command(self, ident: str, key: str, since: float) -> None:
        """定期の仕事`key`のコマンドを`ident`の名で動かし始め、終わりを待たない。  pyfltr: allow-comment"""
        ...

    def command_result(self, ident: str) -> CommandResult | CommandState: ...
    def stop_command(self, ident: str) -> None: ...
    def launch_status(self, key: str) -> Launch:
        """起動の記録を照会するだけで、起動しない。記録がなければ`failed`を返す。  pyfltr: allow-comment"""
        ...

    def drain_remains(self) -> Remains: ...
    def disable_service(self) -> str | None:
        """PCの再起動後に起動しないようにし、できなければ理由を返す。動いているプロセスは止めない。  pyfltr: allow-comment"""
        ...


Outcome = Literal["continue", "stop"]

DELIVERED = frozenset({"reply_started", "steered", "queued", "reply_queued", "reply_duplicate"})
"""agents_serverが本文をオーケストレーターへ渡したか、渡すまで預かった配送の結果。  pyfltr: allow-comment

預かった追送（`reply_queued`）を後で渡せなければ、スーパーバイザーの待機へ通知が届く。
"""
UNRESUMABLE = "unresumable"
"""送信先の会話の記録が無く、どの送信でも再開できない送信の結果。後任へ同じ項目を送る。  pyfltr: allow-comment"""
SEND_FAILED = "send_failed"
"""送信が失敗した結果。一時的な失敗を含むので、`SEND_FAILURE_LIMIT_SECONDS`続いた時だけ交代する。  pyfltr: allow-comment"""
SEND_FAILURE_LIMIT_SECONDS = 900
"""送信の失敗がこの時間続いたら、再開できないとみなして交代する。  pyfltr: allow-comment

起動枠の待ち、配送の成否の未確定、再開の競合は送信の上限（120秒）の数回分で解ける。
"""
FAILURE_WINDOW_SECONDS = 3600
"""この時間内に`supervisor.FAILURE_LIMIT`回オーケストレーターが止まったら、起こし直しを休む。  pyfltr: allow-comment"""
FAILURE_PAUSE_SECONDS = 1800
"""停止の上限に達した後、オーケストレーターの起動を休む時間。休んだ後は失敗を数え直して起動を試す。  pyfltr: allow-comment

起動し直しを続けて費用がかさむのを防ぎつつ、原因が解けたら手作業の再起動なしに復旧させる。
スーパーバイザーを終えてsystemdに起動し直させると、残った失敗の記録で直後に再び止まり、10秒ごとの試行を繰り返すため、自身で休む。
"""
FAILURE_NOTICE_SECONDS = 1800
"""監査役の起動照会かオーケストレーターへの送信が同じ理由でこの時間失敗し続けたら、1回通知する。  pyfltr: allow-comment

送信の交代（`SEND_FAILURE_LIMIT_SECONDS`）と起動の待ち（`LAUNCH_TIMEOUT_SECONDS`）で解けない失敗だけを通知する長さにする。
"""
LATE_LAUNCH_SECONDS = 3600
"""見限った起動を点検のたびに照会する時間。  pyfltr: allow-comment"""
LATE_LAUNCH_INTERVAL_SECONDS = 600
"""`LATE_LAUNCH_SECONDS`を過ぎた起動を、古く照会した順に1件ずつ照会する間隔。  pyfltr: allow-comment

1件ずつにするのは、見限った起動が増え続けても、時間あたりの照会の数を一定に保つためである。
"""
LAUNCH_TIMEOUT_SECONDS = 600
"""起動の結果がこの時間確定しなければ失敗とみなし、次の試行へ進む。  pyfltr: allow-comment

後で現れたオーケストレーターは止める。
"""
DELIVERY_DEADLINE_SECONDS = 540
"""届けるべき項目の最古がこの時間を超えたら、急がない項目だけでも、モデルのturnの途中でも送る。  pyfltr: allow-comment

到着から10分以内に届けるため、取り込みと点検の間隔（各30秒）の分だけ10分より短くする。
監査役は600秒を超えた滞留を起こしの途絶と判定する（`process-loop-audit`の役割文書）。
10分は、変更前の24時間の知らせを再生し、起こす費用の減りが小さくなる長さから選んだ
（`docs/development/design-process-loop.md`「起こし方」）。
"""
HANDOFF_RETRY_SECONDS = 600
"""後任の起動が成立せず前任へ配送を戻した交代を、前任のturnの区切りで試し直すまでの間隔。  pyfltr: allow-comment

間隔を置かないと、起動がすぐ失敗する間は区切りごとに起動を試し、前任へ伝言を届けられない。
"""
HANDOFF_REQUEST = "request"
HANDOFF_DISTRIBUTION = "distribution"
HANDOFF_USAGE = "usage"
"""交代の種類（`pending_handoff`の`kind`）。後任の起動が成立しない間、前任へ配送を戻せる。  pyfltr: allow-comment

`request`はオーケストレーターの求め、`distribution`は配布物の更新、`usage`は利用上限の解除待ちによる交代。
"""
HANDOFF_STALL_SECONDS = 600
"""交代を求めた会話が結果を保留したままでも、伝言を届けずに区切りを待つ秒数。  pyfltr: allow-comment

    残るバックグラウンドの処理が終わらない間は区切りが来ず、待ち続けると交代も起こしも止まる（2026-12-22に約4時間）。
"""
IN_TURN_RETRY_SECONDS = 60
"""turnの途中か保留中に送れなかった時、同じ会話へ送り直すまでの間隔。  pyfltr: allow-comment

交代はturnの区切りの判定に任せる。
"""


def deliverable(item: Mapping[str, Any]) -> bool:
    """届けるべき項目か。伝言のない監査結果（`quiet`）はそれだけでは起こさないので除く。  pyfltr: allow-comment"""
    return not ("audit" in item and item.get("quiet"))


AUDIT_INTERVAL_SECONDS = 3600
"""監査役を起動する間隔。前回の監査の起動から数える。  pyfltr: allow-comment"""
AUDIT_TIMEOUT_SECONDS = 3600
"""監査役のturnがこの時間終わらなければ破棄し、次の間隔で起動し直す。  pyfltr: allow-comment"""
AUDIT_ROLE = "process-loop-audit"
FINISHING_REASON = "稼働中のprocess-loopを続ける起動"
"""オーケストレーターと監査役の起動に渡す`claude_quota_override`。  pyfltr: allow-comment

どちらも着手済みの作業の進行と点検を続ける起動のため、Claude週次枠が尽きる見込みでも止めない。
"""
AUDIT_LABEL = "監査役"
AUDIT_DIRECTORY = "audit"
AUDIT_LAST = "last.md"
AUDIT_LINE_FINDINGS = (
    "監査役（スーパーバイザーが1時間ごとに起動する独立したセッション）の伝言。"
    "各項目を処置するか、処置しない理由をturnの出力に残す（次の監査役が確かめる）。"
)
AUDIT_LINE_QUIET = "監査役（スーパーバイザーが1時間ごとに起動する独立したセッション）の結果。伝言は無い。"
"""process-loop画面は`伝言は無い。`の有無で、監査の伝言の有無を見分ける（`static/process_loop.js`）。  pyfltr: allow-comment"""
AUDIT_URGENT = "【重要】"
"""監査役の返却がこの印を持てば、すぐに起こす。持たない伝言は急がない項目として扱う。  pyfltr: allow-comment"""
AUDIT_NOTHING = "オーケストレーターへの伝言: なし"
"""監査役の返却がこの行を持てば、それだけではオーケストレーターを起こさず、次の起こしに添える。  pyfltr: allow-comment"""
AUDIT_REQUESTS_SAVED = (
    "別の場所への依頼の伝言（スーパーバイザーの記録。配達はatk wi process-loop tell --status <ID>で確かめる）:"
)


class PendingItem(TypedDict, total=False):
    id: Required[str]
    queued_at: float
    unconfirmed_predecessor: str
    lost: int
    session: str | None
    status: str | None
    notice: bool
    body: str | None
    next_action: str
    diagnostic: dict[str, Any]
    notices: str
    repeat: bool
    unsaved_improvements: int
    uwi_answered: str
    target_repo: str
    text: str
    note: str
    said_at: float
    until: str | None
    replaces: str | None
    release: str
    keep: bool
    superseded: bool
    """受理を確かめている間に取り消しか置き換えが届いた指示。一覧へ入れず、送り直さない。  pyfltr: allow-comment"""
    revokes: list[str]
    """取り消しか置き換えが遡る伝言の全部。届いた時に、続けて守る指示の一覧から外す。  pyfltr: allow-comment"""
    audit: str
    quiet: bool
    periodic: str
    urgent: bool
    merge_wait: bool
    queue_counts: dict[str, int | None]
    previous: dict[str, int | None] | None
    last_throughput: dict[str, int] | None
    drain: Literal["start", "resumed", "remains"]
    remains: list[str]


class DrainState(TypedDict):
    """終了待ちの観測。`status`と画面が読む。  pyfltr: allow-comment"""

    at: float
    checked_at: float | None
    workers: int | None
    working: list[str]
    judgments: list[str]
    own: list[str]
    """スーパーバイザー自身の途中の操作。  pyfltr: allow-comment"""
    idle_since: float | None
    """担当がいないまま、同じ`judgments`だけが残り始めた時刻。  pyfltr: allow-comment"""
    reminded_at: float | None


class KeptInstruction(TypedDict):
    id: str
    text: str
    at: float
    said_at: NotRequired[float]
    until: NotRequired[str]


class FailureDisplay(TypedDict):
    stale_after: float
    label: str
    show_reason: bool
    hint: str
    auth: NotRequired[dict[str, Any]]


class _FailureUpdate(TypedDict, total=False):
    update: dict[str, str]


class FailureStreak(FailureDisplay, _FailureUpdate):
    reason: str
    since: float
    notified: bool
    last: NotRequired[float]
    logged: NotRequired[bool]
    distribution_checked: NotRequired[bool]
    proposal: NotRequired[str]
    title: NotRequired[str]
    uwi: NotRequired[str]


@dataclasses.dataclass
class State:
    """スーパーバイザーの永続状態。受付のファイルは内容をここへ書いてから移し、項目は配送が確定してから消す。

    配送は少なくとも1回で、重複はありうる。項目は安定したID（待機記録の連番、共有の受付の伝言のファイル名）を持ち、
    オーケストレーターは処理済みのIDを無視する。  pyfltr: allow-comment
    """

    supervisor_id: str
    orchestrator: str | None = None
    generation: int = 0
    launch_attempt: int = 0
    launch_since: float | None = None
    abandoned: dict[str, float] = dataclasses.field(default_factory=dict)
    """成否が確定しないまま見限ったオーケストレーターの起動の鍵と、見限った時刻。  pyfltr: allow-comment"""
    abandoned_checked: float = 0.0
    distribution: str = ""
    ingested: int = 0
    pending: list[PendingItem] = dataclasses.field(default_factory=list)
    last_wake_at: float = 0.0
    cutoff_delivered: float | None = None
    """配送が確定したリリースの便の締切のうち最新のもの。これより後の締切だけを伝言に載せる。  pyfltr: allow-comment

    起こした時刻で代用すると、後任の起動や配送の打ち切りで、届いていない締切まで届け済みになる。
    最初のオーケストレーターの起動では、その時刻を起点にする。
    """
    last_decision_at: float | None = None
    last_periodic_at: float | None = None
    delivered_queue: dict[str, dict[str, int | None]] = dataclasses.field(default_factory=dict)
    last_throughput: dict[str, int] | None = None
    token_notice: bool = False
    orchestrators: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    pending_handoff: dict[str, str] | None = None
    rotation_notice: dict[str, str] | None = None
    handoff_suspended: dict[str, str] | None = None
    """後任の起動が成立せず、前任へ配送を戻した交代（`pending_handoff`の理由・注記・種類）。  pyfltr: allow-comment

    前任のturnの区切りで`handoff_retry_at`を過ぎていれば、同じ理由で交代を試し直す。
    """
    handoff_retry_at: float | None = None
    turn_items: list[dict[str, str]] = dataclasses.field(default_factory=list)
    """今のオーケストレーターの最後のturn（区切りで起こした後）へ配送が確定した項目のIDと本文の所在。  pyfltr: allow-comment

    交代の後、後任の最初の起こしの交代の行に載せ、前任が処置しなかった伝言を後任が特定できるようにする。
    """
    failures: list[float] = dataclasses.field(default_factory=list)
    failure_pause_until: float | None = None
    """停止の上限に達した時、オーケストレーターの起動を休む期限。  pyfltr: allow-comment"""
    service_scope: str | None = None
    """前の版が記録した、agents_serverの管理領域（`AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE`の値）。  pyfltr: allow-comment

    その領域で動く古い管理サービスの担当と、起動の受付の記録を続けて使うために残す（`runner.py`）。この版は記録しない。
    """
    distribution_seen: str | None = None
    """採用済みと異なる配布物の値のうち最後に見たもの。Noneは不一致が無い。  pyfltr: allow-comment"""
    distribution_first_at: float | None = None
    distribution_changed_at: float | None = None
    budget_wait: dict[str, Any] | None = None
    """Claudeの週予算で待つ区間の提案ID・期限・金額・保存済みの承認依頼。  pyfltr: allow-comment"""
    budget_check_at: float = 0
    usage_wait_claude: bool = False
    usage_limit_until: float | None = None
    """オーケストレーターが解除を待つ上限で失敗した時、後任を起動せずに待つ期限。  pyfltr: allow-comment"""
    rejected_engines: dict[str, float] = dataclasses.field(default_factory=dict)
    """利用上限・残高不足で拒否されたengineと、後任の起動で外しておく期限（epoch秒）。  pyfltr: allow-comment

    期限は拒否された接続のどれかが回復しうる最も早い時刻（解除予定、取れなければ`USAGE_LIMIT_WAIT_SECONDS`後）。
    """
    claude_rejection: dict[str, Any] | None = None
    """Claudeを待つ間（`claude_wait_until`）の、回復を確かめる起点の時刻（`at`）と、分かれば枠の種類（`limit_type`）。

    `at`より後の観測だけを回復の根拠にする。
    pyfltr: allow-comment
    """
    exhaustion: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    rejected_payg: dict[str, float] = dataclasses.field(default_factory=dict)
    """`rejected_engines`のうち従量課金の接続も使えなかったengineと、従量課金も外しておく期限。  pyfltr: allow-comment"""
    launch_payg: dict[str, Any] | None = None
    """試行中の起動の番号（`attempt`）と、その要求へ従量課金だけで試すよう渡したengine（`engines`）。  pyfltr: allow-comment

    受付は同じ番号の最初の要求だけを使うため、照会の間に指定が変われば、どの要求にも含まれたengineだけを残す。
    """
    orchestrator_payg: list[str] = dataclasses.field(default_factory=list)
    """今のオーケストレーターの起動で、従量課金だけで試すよう渡したengine。  pyfltr: allow-comment"""
    payg_stops: list[list[Any]] = dataclasses.field(default_factory=list)
    """`failures`のうち、従量課金だけで試した接続で動いた会話の停止（時刻とengineの組）。  pyfltr: allow-comment"""
    limit_stops: list[list[Any]] = dataclasses.field(default_factory=list)
    """`failures`のうち、利用上限に起因する停止（時刻、engine、復旧を見込む時刻の組）。  pyfltr: allow-comment"""
    auth_stops: list[list[Any]] = dataclasses.field(default_factory=list)
    """`failures`のうち、認証の失敗と判定した停止（時刻、engineの組）。  pyfltr: allow-comment"""
    distribution_update_attempted: list[str] = dataclasses.field(default_factory=list)
    """起動失敗の継続中に`update-dotfiles`を試行済みの公開候補OID。同じ候補で繰り返さない。  pyfltr: allow-comment"""
    distribution_update_status: dict[str, Any] | None = None
    """起動失敗の継続中に行った自ホスト配布物更新の直近の結果。statusとlogsの表示に使う。  pyfltr: allow-comment"""
    failure_pause_cause: str | None = None
    """休止の原因が利用上限の時の、原因と復旧の見込み。表示だけに使う。  pyfltr: allow-comment"""
    quota_seen: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    """オーケストレーターの会話ごとに、待機記録の行から読んだ利用上限・残高不足・認証の失敗の判定（`quota_failure`の公開形）。

    結果を回収した後の照会には判定が残らないため、照会で失敗を見た時にこれを使う。交代で次の会話を採用したら消す。
    pyfltr: allow-comment
    """
    launch_wait_until: float | None = None
    """後任の起動が利用上限・残高不足で使える候補を得られなかった時、起動を試さずに待つ期限。  pyfltr: allow-comment

    交代の途中（`pending_handoff`）でも、この期限までは起動しない。
    """
    launch_wait_engines: list[str] | None = None
    """利用枠による起動の待機をjournalへ書いた時の、外したengineの組。起動できたら消す。  pyfltr: allow-comment

    同じ組で待ちと起動の試行を繰り返す間は書き直さない。
    """
    launch_wait_candidates: list[str] | None = None
    """呼出元の除外だけで起動できなかった時に、最後の点検で工程に見えていた候補。  pyfltr: allow-comment

    `None`は候補列を再点検しない待ち、空の列は外していない候補を1件も観測できなかった待ち。
    """
    periodic_runs: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    """動かしている定期の仕事のコマンド。実行のID、開始と前回の実施の時刻、やり直しかを持つ。  pyfltr: allow-comment"""
    periodic_handed: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    """定期の仕事ごとに、最後に渡すと決めた結果の理由と対象（`subject`）と時刻（`at`）。  pyfltr: allow-comment"""
    merge_wait: MergeWaitHistory | None = None
    """定期のキュー再判定で連続観測した、未割当のマージ用AWIの履歴。  pyfltr: allow-comment"""
    neglect: NeglectHistory | None = None
    """定期のキュー再判定で積んだ、進められるのに担当がいない時間。  pyfltr: allow-comment"""
    periodic_sent: dict[str, float] = dataclasses.field(default_factory=dict)
    """定期の仕事ごとに、期日の行を最後に届けた時刻。単独で起こし直す間隔の判定に使う。  pyfltr: allow-comment"""
    reported: list[str] = dataclasses.field(default_factory=list)
    """通知で取り込んだレーンの報告ファイルのパスの直近分。同じ報告を繰り返す終了の判定に使う。  pyfltr: allow-comment"""
    periodic_origin: float | None = None
    """定期の仕事の期日を、記録も配送も無い時に数える起点（最初のオーケストレーターの起動）。  pyfltr: allow-comment

    `orchestrators`を刈り込んでも変わらないよう、専用の値に持つ。
    """
    orchestrators_pruned_until: float | None = None
    """`orchestrators`を刈り込んだ境界。残る最古の世代の起動時刻で、これより前の世代は記録に無い。  pyfltr: allow-comment"""
    messages_done: list[str] = dataclasses.field(default_factory=list)
    """共有の受付で判定が済んだ伝言の鍵（`message_box.View.judge`が作る）。自分が届ける伝言は項目にコピー済みである。

    印が保持期間より古くなったら刈り込む。  pyfltr: allow-comment
    """
    kept: list[KeptInstruction] = dataclasses.field(default_factory=list)
    """届けた続けて守る指示（`tell --keep`）。  pyfltr: allow-comment

    取り消しか置き換えが届くまで契約の節に書き、全ての後任へ渡す。
    """
    recovered_failures: dict[str, str | None] = dataclasses.field(default_factory=dict)
    """復旧した操作のUWI。保存の応答を失った場合は提案IDから名前を復元する。  pyfltr: allow-comment"""
    failure_streaks: dict[str, FailureStreak] = dataclasses.field(default_factory=dict)
    """操作（`launch`、`launch_query`、`info`、`stops`、`audit_query`、`send`、`step`）ごとに、同じ理由で失敗し続けている理由・最初と最後の時刻・知らせたか。

    成功したら消し、最後の失敗から時間が過ぎた記録は止んだとみなす（`supervisor_streaks.alive`）。
    交代の後も同じ理由の失敗なら続きとして数える。  pyfltr: allow-comment
    """
    send_failed_since: float | None = None
    """今のオーケストレーターへの送信が失敗し続けている最初の時刻。届くか動いていると分かれば消す。  pyfltr: allow-comment"""
    journal_restarts: int = 0
    """待機記録が消えて番号が1から始まり直した回数。項目のIDと本文のファイル名を前の記録と分ける。  pyfltr: allow-comment"""
    legacy_scheduler_id: str | None = None
    """旧スケジューラーの記録（`process-loop/state.json`）を消す前に移した`scheduler_id`。  pyfltr: allow-comment

    消費の集計（`wi-stage-costs`）が旧スケジューラーの起動したレーンを判別するために残す。
    """
    audit_session: str | None = None
    """実行中の監査役の会話ID。turnの終了か打ち切りで破棄して空に戻す。  pyfltr: allow-comment"""
    audit_places: dict[str, str] = dataclasses.field(default_factory=dict)
    """場所の名前とOSから接続先への対応。起動時は予定、成功後は実際に点検できた場所。  pyfltr: allow-comment"""
    audit_abandoned_places: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict)
    audit_deferred_to: str | None = None
    audit_retry_at: float = 0
    audit_attempt: int = 0
    audit_started_at: float | None = None
    """最後に監査役の起動を始めた時刻。次の監査の期日と打ち切りの起点。  pyfltr: allow-comment"""
    audit_succeeded_at: float | None = None
    """最後に監査役の結果を受け取った時刻。  pyfltr: allow-comment"""
    audit_failure_count: int = 0
    """最後の成功以降に続けて失敗した監査役の起動・終了の件数。結果を受け取ったら0へ戻す。  pyfltr: allow-comment"""
    audit_last_failure_at: float | None = None
    audit_last_failure_reason: str | None = None
    audit_launching: bool = False
    audit_ended: bool = False
    audit_abandoned: dict[str, float] = dataclasses.field(default_factory=dict)
    """結果が確定しないまま見限った監査役の起動の鍵と、見限った時刻。後から現れた会話を破棄する。  pyfltr: allow-comment"""
    audit_discarded: list[str] = dataclasses.field(default_factory=list)
    """見限った起動から後で現れて破棄した監査役とオーケストレーターの会話。そのturn終了を担当の終了として転送しない。

    pyfltr: allow-comment
    """
    in_turn_retry_at: float | None = None
    """turnの途中か保留中の送信が届かなかった時、次に送り直してよい時刻。  pyfltr: allow-comment"""
    wake_attempts: dict[str, WakeAttempt] = dataclasses.field(default_factory=dict)
    wake_sequence: int = 0
    drain: DrainState | None = None
    wake_release_required: bool = False
    """現在のオーケストレーターへの起こしが一時でも未確定なら、交代時に書き込みの解放を先に確かめる。  pyfltr: allow-comment"""

    children_from: str | None = None
    """担当の引き取りが済んでいない前任のオーケストレーター。成功するまで点検のたびに試す。  pyfltr: allow-comment"""

    def held_wake_items(self) -> set[str]:
        return {item for attempt in self.wake_attempts.values() for item in attempt["items"]}


def claude_wait_until(state: State) -> float:
    """Claudeを候補から外しているか、止まった会話の解除を待つ期限。待っていなければ過去の時刻か0。  pyfltr: allow-comment"""
    return max(state.rejected_engines.get("claude", 0.0), state.usage_limit_until or 0.0)


def load(directory: pathlib.Path) -> State:
    """保存済みの状態。記録がない時だけ新しく作り、読めない時は`OSError`を送出する。  pyfltr: allow-comment

    新しい状態で上書きすると、担当の所有・未配達の伝言・続けて守る指示を戻せない。
    内容が壊れている時は、元の記録を別名で残してから作り直す。
    """
    try:
        raw = state_file.read_strict(directory)
        broken = raw is not None and not isinstance(raw.get("supervisor_id"), str)
    except ValueError:
        raw, broken = None, True
    if broken:
        kept = directory / f"state.broken-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.json"
        (directory / state_file.NAME).replace(kept)
        print(
            f"ERROR process-loop: スーパーバイザーの状態の内容が壊れているため、{kept}へ残して作り直した",
            file=sys.stderr,
            flush=True,
        )
    if raw is None or broken:
        return State(supervisor_id=str(uuid.uuid4()))
    fields = {field.name for field in dataclasses.fields(State)}
    state = State(**{key: value for key, value in raw.items() if key in fields})
    if isinstance(raw.get("abandoned"), list):
        # 時刻を持たない以前の形式。見限ってから長く過ぎた鍵として扱う。  # pyfltr: allow-comment
        state.abandoned = dict.fromkeys(raw["abandoned"], 0.0)
    if "cutoff_delivered" not in raw and state.last_wake_at:
        state.cutoff_delivered = state.last_wake_at
    legacy_unconfirmed = raw.get("wake_unconfirmed") or state.send_failed_since is not None
    if "wake_attempts" not in raw and legacy_unconfirmed and state.orchestrator:
        state.wake_release_required = True
        state.send_failed_since = None
        if state.pending_handoff is not None:
            state.pending_handoff["release"] = "waiting"
        state.wake_attempts["legacy"] = WakeAttempt(
            session=state.orchestrator,
            items=[item["id"] for item in state.pending],
            at=state.last_wake_at,
            periodic={},
            rotation=None,
            cutoff=None,
            token_notice=False,
        )
    return state


def record_exhaustion(state: State, now: float, causes: list[str]) -> None:
    """最後の原因が変わった時だけ区間を切り、空の原因で起動の回復を記録する。  pyfltr: allow-comment"""
    history = state.exhaustion
    if causes == (history[-1]["causes"] if history else []):
        return
    history.append({"at": now, "causes": causes})
    while len(history) > 1 and history[1]["at"] <= now - 7 * 86400:
        history.pop(0)


def blocked_connections(launch: Launch, skipped: Iterable[str]) -> list[str]:
    causes = {f"{item.engine}: {item.reason}" for item in _launch_exclusions(launch) if item.quota}
    causes.update(f"{engine}: 利用上限・残高不足で除外中" for engine in skipped)
    return sorted(causes) or ["接続不明: 利用上限・残高不足"]
