import dataclasses
import pathlib
import typing

from agent_toolkit._atk import session_delegations
from agent_toolkit._atk.session_record_format import as_text
from agent_toolkit._common.record_rows import decode_row
from agent_toolkit._common.runtime_inserted import is_runtime_generated, is_runtime_inserted_text


def _first_line(value: typing.Any) -> str | None:
    text = as_text(value)
    if text is None:
        return None
    lines = text.splitlines()
    return lines[0] if lines else None


def _is_user_record(record: dict[str, typing.Any], engine: str) -> bool:
    if engine == "claude":
        return record.get("type") == "user"
    payload = record.get("payload")
    return isinstance(payload, dict) and payload.get("role") == "user"


SummaryFields = tuple[str | None, str | None, bool | None, str | None]

_USER_MARKER = b'"user"'


def _codex_parent_thread_id(payload: dict[str, typing.Any]) -> str | None:
    source = payload.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    return parent if isinstance(parent, str) and parent else None


class _SummaryScan:
    def __init__(self, engine: str, *, include_message: bool = False) -> None:
        self.engine = engine
        self.include_message = include_message
        self.parent_thread_id: str | None = None
        self.meta_seen = False
        self.cwd: str | None = None
        self.first_user_message: str | None = None
        self.first_user_seen = False
        self.first_visible_user_seen = False
        self.started_at: str | None = None
        self.first_timestamp: str | None = None

    def _identified(self) -> bool:
        return self.cwd is not None and self.started_at is not None and (self.engine == "claude" or self.meta_seen)

    @property
    def done(self) -> bool:
        return self.first_visible_user_seen and self._identified()

    def wants(self, line: bytes) -> bool:
        if self.done:
            return False
        return not self._identified() or _USER_MARKER in line

    def feed(self, record: dict[str, typing.Any]) -> None:
        if self.first_timestamp is None and isinstance(record.get("timestamp"), str):
            self.first_timestamp = record["timestamp"]
        if self.engine == "claude":
            if self.started_at is None:
                self.started_at = self.first_timestamp
            if self.cwd is None and isinstance(record.get("cwd"), str):
                self.cwd = record["cwd"]
            if not self.first_visible_user_seen and _is_user_record(record, self.engine):
                self.first_user_seen = True
                message = record.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                text = as_text(content)
                if not is_runtime_generated(record) and not (text and is_runtime_inserted_text(text)):
                    self.first_visible_user_seen = True
                    if self.include_message:
                        self.first_user_message = _first_line(content)
            return
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        is_meta = record.get("type") == "session_meta"
        if is_meta and not self.meta_seen:
            self.meta_seen = True
            # 親threadはCodex自身のサブエージェントの記録だけが持ち、最初の`session_meta`行の値を使う。
            # 2行目以降の`session_meta`行は親thread側のメタデータのコピーであり、記録自身を表さないためである。
            # pyfltr: allow-comment(外部制約)
            self.parent_thread_id = _codex_parent_thread_id(payload)
        if self.started_at is None and is_meta and isinstance(payload.get("timestamp"), str):
            self.started_at = payload["timestamp"]
        if self.cwd is None and is_meta and isinstance(payload.get("cwd"), str):
            self.cwd = payload["cwd"]
        if not self.first_visible_user_seen and _is_user_record(record, self.engine):
            self.first_user_seen = True
            content = payload.get("content")
            text = as_text(content)
            if not (text and is_runtime_inserted_text(text)):
                self.first_visible_user_seen = True
                if self.include_message:
                    self.first_user_message = _first_line(content)

    def fields(self, *, readable: bool) -> SummaryFields:
        has_user = self.first_user_seen if readable else None
        return self.cwd, self.started_at or self.first_timestamp, has_user, self.parent_thread_id


@dataclasses.dataclass(frozen=True)
class RecordScan:
    fields: SummaryFields
    labels: dict[str, str]
    delegated_ids: frozenset[str]


def scan_record(path: pathlib.Path, engine: str, *, delegations: bool = True) -> RecordScan:
    """記録を1回だけ開き、一覧が記録1件ごとに求める値を1つの走査で求める。

    全件で保持する選別メタ情報だけを返し、表示本文は選択後に`first_user_message`で取得する。
    行は要約と子セッションIDのどちらかが結果を変え得る場合だけJSONとして解析する。
    記録を読み取れない場合は、要約の発話の有無を`None`、子セッションIDを空集合とする。

    記録単位の値を加える時は、記録を別に開く関数を足さずこの走査へ加える。値ごとに開くと、起動直後や単発の`list`の
    初回走査で全記録の読み込みが値の数だけ増える。2026-10-07に走査対象約3,600件・約6GBのホストで、リモートヘルパーの
    単発`list`は1回読みへ改める前の148.8〜173.2秒から31.8〜66.5秒になった（負荷平均15〜28の条件で交互に2回ずつ計測）。
    pyfltr: allow-comment(判断の理由)
    """
    summary = _SummaryScan(engine)
    collector = session_delegations.DelegationCollector(engine) if delegations else None
    readable = True
    try:
        with path.open("rb") as stream:
            for raw in stream:
                if collector is None and summary.done:
                    break
                summary_wants = summary.wants(raw)
                delegation_wants = collector is not None and collector.wants(raw)
                if not summary_wants and not delegation_wants:
                    continue
                if (record := decode_row(raw)) is None:
                    continue
                if summary_wants:
                    summary.feed(record)
                if delegation_wants and collector is not None:
                    collector.feed(record)
    except OSError:
        readable = False
    delegated = collector.children if collector is not None and readable else frozenset()
    labels = collector.labels if collector is not None and readable else {}
    return RecordScan(fields=summary.fields(readable=readable), delegated_ids=delegated, labels=labels)


def first_user_message(path: pathlib.Path, engine: str) -> str | None:
    summary = _SummaryScan(engine, include_message=True)
    try:
        with path.open("rb") as stream:
            for line in stream:
                if _USER_MARKER not in line or (record := decode_row(line)) is None:
                    continue
                summary.feed(record)
                if summary.first_visible_user_seen:
                    break
    except OSError:
        pass
    return summary.first_user_message


def has_user_message(path: pathlib.Path, engine: str) -> bool | None:
    try:
        with path.open("rb") as stream:
            for line in stream:
                if _USER_MARKER not in line or (record := decode_row(line)) is None:
                    continue
                if _is_user_record(record, engine):
                    return True
    except OSError:
        return None
    return False
