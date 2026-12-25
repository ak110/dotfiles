"""接続先や子プロセスが返すエラー本文・標準エラーは、接続や実行時の入力に含めた認証値や環境変数を反射しうる。
エラーコード、例外型、接続先、session識別子、commit OID、パスは原因調査に使うため保持する。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterator, Sequence
from typing import Any, BinaryIO, Literal, NamedTuple

REDACTED = "[REDACTED]"

_VALUE = r"""(?:\\"(?:\\.|[^"\\])*\\"|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}\]&]+)"""


_SEPARATOR = r"""(?:[ \t]*:\s*(?=\\?["'])|[ \t]*[:=][ \t]*)"""
_AUTHORIZATION = re.compile(
    r"""(\b(?:proxy[-_])?authorization(?:\\?["'])?""" + _SEPARATOR + r""")"""
    r"""(?:\\"(?:\\.|[^"\\])*\\"|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|"""
    r"""(?:(?:Bearer|Basic|Digest|Negotiate)[ \t]+)?[^\s,;}\]&]+)""",
    re.IGNORECASE,
)
_NAMED_SECRET = re.compile(
    r"""(\b[\w.-]*(?:api[ _-]?key|token|secret|password|passwd)[\w.-]*(?:\\?["'])?""" + _SEPARATOR + r""")""" + _VALUE,
    re.IGNORECASE,
)
_SECRET_NAME = re.compile(
    r"(?:(?:proxy[-_])?authorization|[\w.-]*(?:api[ _-]?key|token|secret|password|passwd)[\w.-]*)", re.IGNORECASE
)
_SCHEME_CREDENTIAL = re.compile(r"(\b(?:Bearer|Basic)[ \t]+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)

_URL_USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s/@:]*(?::[^\s/@]*)?@", re.IGNORECASE)
_QUERY_CREDENTIAL = re.compile(
    r"([?&](?:jwt|[\w.-]*(?:token|key|secret|password|passwd|signature|sig|auth|credential)[\w.-]*)=)[^&#\s\"']+",
    re.IGNORECASE,
)
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)

GITHUB_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"ghs_[0-9]+_[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"|gh[posu]_[A-Za-z0-9]{36}"
    r"|ghr_[A-Za-z0-9]{76}"
    r"|github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}"
    r")(?![A-Za-z0-9_])"
)


_ESCAPE = re.compile(r"""\\+[nrtu"']""")
_EXPRESSION = re.compile(r"(?:[A-Za-z_][\w.]*)?[(\[{]")
# `<ファイル>:<行番号>:<行>`と`<ファイル>::<試験名>`では、ファイル名に`token`があっても、続きはその値ではない。
# pyfltr: allow-comment(判断の理由)
_LOCATION = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,9}:(?:[0-9]{1,6}[:-]|:)")
_ASCII_VALUE = re.compile(r"[^\w -~]*([ -~]+)")
_UNQUOTED_HEADER = re.compile(r"""[^\r\n"']{0,1000}""")


def _written_values(value: str) -> list[str]:
    for quote in ('\\"', '"', "'"):
        if len(value) >= 2 * len(quote) and value.startswith(quote) and value.endswith(quote):
            return [value[len(quote) : -len(quote)]]
    value = _ESCAPE.split(value, maxsplit=1)[0]
    return re.split(r"""[()\[\]{}"']""", value) if _EXPRESSION.match(value) else [value]


def _candidates(text: str) -> Iterator[str]:
    for match in _AUTHORIZATION.finditer(text):
        header = match[0][len(match[1]) :]
        if not header.startswith(('\\"', '"', "'")) and (rest := _UNQUOTED_HEADER.match(text, match.end(1))):
            header = _ESCAPE.split(rest[0], maxsplit=1)[0]
        for part in _written_values(header):
            yield from re.split(r"[\s,;=]+", part)
    for pattern in (_NAMED_SECRET, _SCHEME_CREDENTIAL, _QUERY_CREDENTIAL):
        for match in pattern.finditer(text):
            yield from _written_values(match[0][len(match[1]) :])
    for match in _URL_USERINFO.finditer(text):
        yield from match[0][len(match[1]) : -1].split(":")


def credential_values(text: str) -> Iterator[str]:
    for value in _candidates(_LOCATION.sub(" ", text)):
        if written := _ASCII_VALUE.match(value):
            yield written[1]


def redact_secrets(text: str) -> str:
    text = _PRIVATE_KEY.sub(REDACTED, text)
    text = _AUTHORIZATION.sub(rf'\1"{REDACTED}"', text)
    text = _NAMED_SECRET.sub(rf'\1"{REDACTED}"', text)
    text = _SCHEME_CREDENTIAL.sub(rf"\1{REDACTED}", text)
    text = _URL_USERINFO.sub(rf"\1{REDACTED}@", text)
    text = _QUERY_CREDENTIAL.sub(rf"\1{REDACTED}", text)
    return GITHUB_TOKEN.sub(REDACTED, text)


def redact_diagnostic_values(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {
            key: REDACTED
            if isinstance(key, str) and _SECRET_NAME.fullmatch(key) and isinstance(item, str)
            else redact_diagnostic_values(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_diagnostic_values(item) for item in value]
    return value


def diagnostic_excerpt(
    text: str,
    *,
    prefix_chars: int | None = None,
    prefix_bytes: int | None = None,
    tail_chars: int | None = None,
    tail_lines: int | None = None,
    collapse_whitespace: bool = False,
    omission: str = "",
) -> str:
    safe = redact_secrets(text)
    if collapse_whitespace:
        safe = re.sub(r"\s+", " ", safe)
    if tail_lines is not None:
        safe = "\n".join(safe.strip().splitlines()[-tail_lines:]) if tail_lines else ""
    if tail_chars is not None:
        safe = (omission + safe[-tail_chars:] if tail_chars else omission) if len(safe) > tail_chars else safe
    if prefix_chars is not None:
        safe = safe[:prefix_chars]
    if prefix_bytes is not None:
        safe = safe.encode()[:prefix_bytes].decode(errors="ignore")
    return safe


def diagnostic_line_excerpt(text: str, *, line_chars: int, select: Callable[[list[str]], Sequence[int | str]]) -> list[str]:
    lines = redact_secrets(text).splitlines()
    clipped = [line[:line_chars] for line in lines]
    return [clipped[item] if isinstance(item, int) else item[:line_chars] for item in select(lines)]


def diagnostic_head(data: bytes, *, limit_bytes: int, reached_read_limit: bool) -> str:
    """読取の上限に達した時（`reached_read_limit`）だけ、末尾の行が認証値の途中で終わっているか判定できないため
    転載しない。 pyfltr: allow-comment(判断の理由)
    """
    if reached_read_limit:
        data = data.rpartition(b"\n")[0]
    return diagnostic_excerpt(data.decode("utf-8", errors="replace").strip(), prefix_bytes=limit_bytes)


class ByteDiagnosticLine:
    def __init__(self, text: str, *, line_bytes: int) -> None:
        self.text = diagnostic_excerpt(text, prefix_bytes=line_bytes)
        self.size = len(self.text.encode()) + 1


def newest_diagnostic_lines(lines: Sequence[ByteDiagnosticLine], *, total_bytes: int) -> list[str]:
    kept: list[str] = []
    for line in reversed(lines):
        if line.size > total_bytes:
            break
        total_bytes -= line.size
        kept.append(line.text)
    return kept[::-1]


RETAINED_BYTES = 8 * 1024 * 1024
"""末尾だけを保持して窓の中で秘匿の文脈を推定すると、窓より前で始まる鍵や値の文脈を失う。
2026-11-22の観測では、管理サービスの世代の標準エラー19件は中央値217バイト、最大637KBだった。
pyfltr: allow-comment(判断の理由)
"""


class DiagnosticExcerpt(NamedTuple):
    text: str
    omitted: bool
    source_bytes: int


def _excerpt(
    safe: str, *, limit: int, unit: Literal["bytes", "chars"], source_bytes: int, overflowed: bool
) -> DiagnosticExcerpt:
    if overflowed:
        safe = (
            f"（出力が{source_bytes}バイトで保持の上限{RETAINED_BYTES}バイトを超えたため、秘匿を確定できず本文を転載しない。"
            "全文は元の出力先で確認してください）"
        )
    if unit == "chars":
        return DiagnosticExcerpt(safe[-limit:] if limit else "", overflowed or len(safe) > limit, source_bytes)
    encoded = safe.encode()
    text = encoded[-limit:].decode(errors="ignore") if limit else ""
    return DiagnosticExcerpt(text, overflowed or len(encoded) > limit, source_bytes)


class DiagnosticTail:
    def __init__(self, limit: int, *, unit: Literal["bytes", "chars"] = "bytes") -> None:
        self.limit = limit
        self.unit: Literal["bytes", "chars"] = unit
        self._buffer = bytearray()
        self._total = 0

    def feed(self, chunk: bytes | str) -> None:
        data = chunk.encode() if isinstance(chunk, str) else chunk
        self._total += len(data)
        if self._total > RETAINED_BYTES:
            self._buffer.clear()
        else:
            self._buffer.extend(data)

    def excerpt(self) -> DiagnosticExcerpt:
        overflowed = self._total > RETAINED_BYTES
        safe = "" if overflowed else redact_secrets(self._buffer.decode("utf-8", errors="replace"))
        return _excerpt(safe, limit=self.limit, unit=self.unit, source_bytes=self._total, overflowed=overflowed)


def read_diagnostic_tail(stream: BinaryIO, *, limit: int) -> DiagnosticExcerpt:
    size = stream.seek(0, 2)
    if size > RETAINED_BYTES:
        return _excerpt("", limit=limit, unit="bytes", source_bytes=size, overflowed=True)
    stream.seek(0)
    tail = DiagnosticTail(limit)
    while chunk := stream.read(65536):
        tail.feed(chunk)
    return tail.excerpt()


def exception_excerpt(error: BaseException, *, chars: int = 600) -> str:
    """標準エラーは、警告やTracebackの後に原因が出るため末尾を残す。 pyfltr: allow-comment(判断の理由)"""
    raw = error.stderr if isinstance(error, subprocess.CalledProcessError) else None
    detail = (raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw or "").strip()
    if detail:
        return diagnostic_excerpt(detail, tail_chars=chars, omission="…", collapse_whitespace=True)
    return diagnostic_excerpt(str(error), prefix_chars=chars, collapse_whitespace=True)
