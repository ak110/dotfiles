"""セッション記録（JSONL）を1行ずつ読む入口。

行の決まりを読む処理ごとに持つと、同じ会話の発話や操作の件数が画面・フック・費用・振り返りで一致しなくなる。
セッション記録を読む処理は、行の復元、書き直された行の判定、記録の生の欄の名前をここにだけ置く。

圧縮で書き直された行は、`uuid`が新しくなり、`copyOf`に元の行の`uuid`を持つ。
会話を分岐した記録は圧縮の境界から始まり、元の行を含まないことがある。
入力を失わないため、元の行が同じ記録の前にある時だけ書き直した行とみなし、`copyOf`がない行は残す。
費用と使用量だけは、元の行がなくても`original_id`で除く。
書き直した応答の行は、元の行と同じ`message.id`を持ちながら使用量が0になり、後の行を使うと元の使用量が消えるため。
pyfltr: allow-comment(外部制約)
"""

import json
import os
import re
import typing
from collections.abc import Iterable, Iterator, Mapping

type Entry = dict[str, typing.Any]

SIDECHAIN = "isSidechain"
COPY = "copyOf"
PARENT = "parentUuid"
CODEX_ITEM = "response_item"
CODEX_EVENT = "event_msg"
COMPACT_SUMMARY = "isCompactSummary"

_BLOCK_BYTES = 1 << 20
_JSON_WHITESPACE = " \t\n\r"
_SCAN_BUDGET_FACTOR = 64
_DECODER = json.JSONDecoder()
_PARTIAL_HEAD = re.compile(rb'^\{"timestamp":"[^"]*","ordinal":(\d+),"type":"([^"]+)",')
_SURROGATE_ESCAPE = re.compile(rb"\\u[dD]")
_PAYLOAD = b'"payload":'


class Row(typing.NamedTuple):
    number: int
    raw: bytes
    entry: Entry


class Skipped(typing.NamedTuple):
    number: int
    raw: bytes
    reason: typing.Literal["superseded", "zero-filled", "joined", "unreadable"]
    replaced_by: int | None = None
    ordinal: int | None = None
    entry_type: str | None = None


def split_joined_line(line: bytes) -> tuple[int, Entry] | None:
    """Claude Codeのセッション記録で、書き込みの途中で途切れた断片に完全な記録が連結された行を観測した。
    行の途中の`{"`から行末までが単独でJSONのオブジェクトとして成立し、`type`キーを持つ最も早い位置を境界とし、境界のバイト
    位置と後半の記録を返す。
    `type`を要件にするのは、途切れた文字列の中のJSONらしい文字列を記録と誤認しないためである。
    行全体の構文エラーが行末で起きる行は、末尾が欠けただけの1記録と、断片が`:`や`[`の直後で途切れて次の記録が続いた連
    結行の両方でありうる。
    前者では入れ子の`type`付きオブジェクト（content blockなど）が行末まで成立するため、この形では後半が記録の最上位にだけ現
    れる`sessionId`も持つ場合に限り連結とする。 pyfltr: allow-comment(外部制約)
    """

    text = line.decode("utf-8", "surrogateescape")
    content_end = len(text.rstrip(_JSON_WHITESPACE))
    try:
        json.loads(text)
    except json.JSONDecodeError as e:
        required_keys = ("type", "sessionId") if e.pos >= content_end else ("type",)
    except RecursionError:
        return None
    else:
        return None
    budget = _SCAN_BUDGET_FACTOR * len(text)
    start = text.find('{"', 1)
    while start >= 0:
        try:
            tail, end = _DECODER.raw_decode(text, start)
        except json.JSONDecodeError as e:
            tail, end = None, e.pos
        except RecursionError:
            tail, end = None, len(text)
        budget -= end - start
        if budget < 0:
            return None
        if isinstance(tail, dict) and end >= content_end and all(key in tail for key in required_keys):
            byte_start = len(text[:start].encode("utf-8", "surrogateescape"))
            if _is_json(line[byte_start:]):
                return None if _is_json(line[:byte_start]) else (byte_start, tail)
        start = text.find('{"', start + 1)
    return None


def _is_json(data: bytes) -> bool:
    try:
        json.loads(data)
    except ValueError, RecursionError:
        return False
    return True


def without_lone_surrogates(value: typing.Any) -> typing.Any:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return value
    if isinstance(value, list):
        return [without_lone_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {without_lone_surrogates(key): without_lone_surrogates(item) for key, item in value.items()}
    return value


def _located(raw: bytes) -> tuple[int, Entry] | None:
    start = 0
    entry: object
    try:
        entry = _DECODER.decode(raw.decode("utf-8"))
    except ValueError as error:
        if (joined := split_joined_line(raw)) is not None:
            start, entry = joined
        elif isinstance(error, UnicodeDecodeError):
            try:
                entry = json.loads(raw.decode("utf-8", "replace"))
            except ValueError, RecursionError:
                return None
        else:
            return None
    except RecursionError:
        return None
    if not isinstance(entry, dict):
        return None
    if _SURROGATE_ESCAPE.search(raw):
        entry = without_lone_surrogates(entry)
    return start, entry


def decode_row(raw: bytes) -> Entry | None:
    located = _located(raw)
    return None if located is None else located[1]


def _bytes_lines(source: str | bytes) -> Iterator[bytes]:
    data = source.encode("utf-8", "surrogatepass") if isinstance(source, str) else source
    position = 0
    while (end := data.find(b"\n", position)) >= 0:
        yield data[position:end]
        position = end + 1
    yield data[position:]


def rows(
    source: str | bytes | Iterable[bytes], *, history: RowHistory | None = None, skipped: list[Skipped] | None = None
) -> Iterator[Row]:
    """行をバイト列の改行だけで区切り、JSON文字列内のU+2028を行区切りとしない。
    `history`を渡すと、圧縮で書き直された行を除く。 pyfltr: allow-comment(判断の理由)
    """
    pending: list[tuple[int, bytes]] = []
    previous_ordinal: int | None = None
    for number, line in enumerate(_bytes_lines(source) if isinstance(source, (str, bytes)) else source, start=1):
        raw = line.removesuffix(b"\n").removesuffix(b"\r")
        if not raw or raw.isspace():
            continue
        located = _located(raw)
        if located is None:
            pending.append((number, raw))
            continue
        start, entry = located
        if skipped is not None:
            if pending:
                skipped.extend(_classified(pending, number, raw, previous_ordinal))
            if start:
                skipped.append(Skipped(number, raw[:start], "joined"))
        pending.clear()
        ordinal = entry.get("ordinal")
        previous_ordinal = ordinal if isinstance(ordinal, int) else None
        if history is None or not history.repeats(entry):
            yield Row(number, raw[start:], entry)
    if skipped is not None:
        skipped.extend(Skipped(number, raw, "unreadable") for number, raw in pending)


def _classified(
    pending: list[tuple[int, bytes]], number: int, following: bytes, previous_ordinal: int | None
) -> Iterator[Skipped]:
    """次の2つは、内容が失われていない。
    Codexのrolloutでは、途中で終わった行（JSONの文字列やUTF-8の多バイト文字の途中で終わった行）の直後に、同じ
    `ordinal`の完全な行が書かれた記録を観測した。
    OSの異常終了後のCodexのrolloutでは、NULの並びに続いて断片だけが残る行を観測した。 pyfltr: allow-comment(外部制約)
    """
    head = _PARTIAL_HEAD.match(following)
    ordinal = int(head.group(1)) if head is not None else None
    entry_type = head.group(2).decode("utf-8", "replace") if head is not None else None
    if (
        ordinal is not None
        and previous_ordinal is not None
        and ordinal == previous_ordinal + 1
        and all(raw.startswith(b"\0") for _, raw in pending)
    ):
        for broken, raw in pending:
            yield Skipped(broken, raw, "zero-filled", number, ordinal, entry_type)
        return
    for index, (broken, raw) in enumerate(pending, start=1):
        if index == len(pending) and head is not None and _is_beginning_of(raw, following, head):
            yield Skipped(broken, raw, "superseded", number, ordinal, entry_type)
        else:
            yield Skipped(broken, raw, "unreadable")


def _is_beginning_of(broken: bytes, complete: bytes, complete_head: re.Match[bytes]) -> bool:
    head = _PARTIAL_HEAD.match(broken)
    marker = broken.find(_PAYLOAD)
    start = complete.find(_PAYLOAD)
    return (
        head is not None
        and marker >= 0
        and start >= 0
        and (int(head.group(1)), head.group(2)) == (int(complete_head.group(1)), complete_head.group(2))
        and complete[start:].startswith(broken[marker:])
    )


def lost(skipped: Iterable[Skipped]) -> int:
    return sum(item.reason in {"joined", "unreadable"} for item in skipped)


def original_id(entry: Entry) -> str | None:
    value = entry.get(COPY)
    return value if isinstance(value, str) and value else None


class RowHistory:
    def __init__(self) -> None:
        self._identifiers: set[str] = set()

    def repeats(self, entry: Entry) -> bool:
        if isinstance(identifier := entry.get("uuid"), str):
            self._identifiers.add(identifier)
        return original_id(entry) in self._identifiers


def recorded_before(path: str | os.PathLike[str], entry: Entry, end: int | None = None) -> bool:
    """元の行は境界の直前にあるため、後ろから探す。 pyfltr: allow-comment(判断の理由)"""
    if (identifier := original_id(entry)) is None:
        return False
    pattern = re.compile(rb'"uuid":\s?"' + re.escape(identifier.encode()) + b'"')
    with open(path, "rb") as stream:
        position = stream.seek(0, os.SEEK_END) if end is None else end
        following = b""
        while position:
            start = max(0, position - _BLOCK_BYTES)
            stream.seek(start)
            block = stream.read(position - start) + following
            if pattern.search(block):
                return True
            following = block[: len(pattern.pattern)]
            position = start
    return False


def is_sidechain(entry: Mapping[str, typing.Any]) -> bool:
    return entry.get(SIDECHAIN) is True


def is_compact_summary(entry: Mapping[str, typing.Any]) -> bool:
    return entry.get(COMPACT_SUMMARY) is True


def is_compact_boundary(entry: Mapping[str, typing.Any]) -> bool:
    return entry.get("type") == "system" and entry.get("subtype") == "compact_boundary"


def starts_turn(entry: Mapping[str, typing.Any]) -> bool:
    """Claude Codeがターンの始まりとして記録した入力か（2.1.336〜2.1.358で確認）。

    予約の実行やほかの会話からの伝言は`isMeta`が真で、本文の書き出しでも見分けられない。
    Stopフックで続いたターンは、`turnOrigin`のない案内か、`turnOrigin`があっても本文のない入力で始まる。
    pyfltr: allow-comment(外部制約)
    """
    message = entry.get("message")
    return (
        entry.get("type") == "user"
        and isinstance(entry.get("turnOrigin"), str)
        and isinstance(message, dict)
        and bool(message.get("content"))
    )


def is_codex_item(entry: Mapping[str, typing.Any]) -> bool:
    return entry.get("type") == CODEX_ITEM


def is_codex_event(entry: Mapping[str, typing.Any]) -> bool:
    return entry.get("type") == CODEX_EVENT


def codex_item(entry: Mapping[str, typing.Any]) -> Entry | None:
    return _payload(entry) if is_codex_item(entry) else None


def codex_event(entry: Mapping[str, typing.Any]) -> Entry | None:
    return _payload(entry) if is_codex_event(entry) else None


def may_be_codex_event(line: bytes) -> bool:
    return CODEX_EVENT.encode() in line or b"\\u" in line


def _payload(entry: Mapping[str, typing.Any]) -> Entry | None:
    payload = entry.get("payload")
    return payload if isinstance(payload, dict) else None
