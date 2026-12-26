from __future__ import annotations

import json
from typing import Literal

import pytest

from agent_toolkit._common import diagnostic_redaction

_SECRET = "s3cr3t-Value_0123456789abcdefXYZ"

_KEY = "PRIVATE" + " KEY"


@pytest.mark.parametrize(
    "text",
    [
        f"Authorization: Bearer {_SECRET}",
        f'{{"Authorization": "Basic {_SECRET}"}}',
        f"proxy-authorization={_SECRET}",
        f"OPENAI_API_KEY={_SECRET}",
        f'{{"refresh_token": "{_SECRET}"}}',
        f"password: '{_SECRET}'",
        f"git fetch https://user:{_SECRET}@github.com/ak110/dotfiles.git",
        f"https://{_SECRET}@example.com/repo",
        f"GET https://api.example.com/v1/items?id=3&access_token={_SECRET}&page=2",
        f"-----BEGIN OPENSSH {_KEY}-----\n{_SECRET}\nAAAA\n-----END OPENSSH {_KEY}-----",
        f"-----BEGIN RSA {_KEY}-----\n{_SECRET}\n(truncated)",
    ],
)
def test_credentials_are_redacted(text: str) -> None:
    redacted = diagnostic_redaction.redact_secrets(text)
    assert _SECRET not in redacted
    assert diagnostic_redaction.REDACTED in redacted


@pytest.mark.parametrize(
    "credential",
    [
        f"Bearer {_SECRET}",
        f"Basic {_SECRET}",
        f"Authorization: {_SECRET}",
        f"https://user:{_SECRET}@example.com/x",
        f"API_TOKEN={_SECRET}",
    ],
)
def test_credentials_after_japanese_are_redacted_like_after_a_space(credential: str) -> None:
    redact = diagnostic_redaction.redact_secrets
    spaced = redact(f"接続の設定は {credential}")
    assert _SECRET not in spaced
    assert redact(f"接続の設定は{credential}") == spaced.replace(" ", "", 1)


def test_non_secret_diagnostics_are_kept() -> None:
    text = (
        "RuntimeError: HTTP 401 from https://api.example.com/v1/items?id=3&page=2\n"
        "session_id=01a1d257-83f8-7693-8dd3-10e1bea8ba9b commit=bfa3e831100f92020e4a7f9201194e569ac771ed\n"
        "path=/home/aki/dotfiles/agent-toolkit/agent_toolkit/_common/diagnostic_redaction.py stage=start"
    )
    assert diagnostic_redaction.redact_secrets(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "FAILED agent_toolkit/_common/shell_tokens_test.py::test_quotes - AssertionError",
        "FAILED tests/secret_values_test.py::TestToken::test_quotes[a:b] - AssertionError",
        "agent_toolkit/_common/bash_tokens.py:114: ValueError",
        "_atk/secret_values.py:356",
        "bash_tokens.py:114で失敗した",
        "src/tokens.ts:12:34 - error TS2322",
        "max_tokens: 200000 > 64000, which is the maximum allowed",
        '{"message": "max_tokens: 200000", "input_tokens": 1234, "output_tokens":5}',
        "max_tokens=200000.",
        "micromark-util-subtokenize: 2.1.0",
        "tokenizer=cl100k_base",
    ],
)
def test_locations_token_counts_and_other_words_are_kept(text: str) -> None:
    assert diagnostic_redaction.redact_secrets(text) == text


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("token=12345678", "12345678"),
        ("password: 12345678", "12345678"),
        ("db.password:123456", "123456"),
        ("app.token.prod:123456", "123456"),
        (f"auth_tokens: {_SECRET}", _SECRET),
        ("auth_tokens: 1234abcd", "1234abcd"),
        (f"tokenizer_secret={_SECRET}", _SECRET),
        (f"tokenIssuer={_SECRET}", _SECRET),
        (f"GITHUBTOKEN={_SECRET}", _SECRET),
        (f"bash_tokens.py:114:token={_SECRET}", _SECRET),
        (f"bash_tokens.py:114-token={_SECRET}", _SECRET),
        (f"--token={_SECRET}", _SECRET),
        (f"config.py::password={_SECRET}", _SECRET),
        (f"password: secret.py:12:{_SECRET}", _SECRET),
    ],
)
def test_values_that_only_resemble_locations_or_counts_are_redacted(text: str, value: str) -> None:
    redacted = diagnostic_redaction.redact_secrets(text)
    assert value not in redacted
    assert diagnostic_redaction.REDACTED in redacted


def test_redaction_keeps_line_structure_and_surrounding_text() -> None:
    redacted = diagnostic_redaction.redact_secrets(f"stage=fetch\nAuthorization: Bearer {_SECRET}\nexit=128")
    assert redacted.splitlines()[0] == "stage=fetch"
    assert redacted.splitlines()[2] == "exit=128"


@pytest.mark.parametrize("credential", [f"Bearer {_SECRET}", f"Basic {_SECRET}", _SECRET])
def test_authorization_preserves_following_diagnostics(credential: str) -> None:
    suffix = "code=E401 host=example.test stage=start"
    saved = diagnostic_redaction.redact_secrets(f"Authorization: {credential} {suffix}")
    assert _SECRET not in saved
    assert suffix in saved


def test_diagnostic_tail_redacts_whole_before_taking_tail() -> None:
    data = b"x" * 1000 + b"https://" + b"A" * 150 + b"@example.org\nOK\n"
    result = _tail(data, limit=64)
    assert result == (diagnostic_redaction.redact_secrets(data.decode()).encode()[-64:].decode(), True, len(data))
    assert "A" * 10 not in result.text


def test_diagnostic_tail_omits_body_over_retained_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diagnostic_redaction, "RETAINED_BYTES", 100)
    tail = diagnostic_redaction.DiagnosticTail(64)
    for _ in range(10):
        tail.feed(f"{_SECRET}\n")
    result = tail.excerpt()
    assert _SECRET not in result.text
    assert result.omitted
    assert "全文は元の出力先で確認してください" in result.text


def _tail(data: bytes, *, limit: int, chunk: int = 65536) -> diagnostic_redaction.DiagnosticExcerpt:
    tail = diagnostic_redaction.DiagnosticTail(limit)
    for start in range(0, len(data), chunk):
        tail.feed(data[start : start + chunk])
    return tail.excerpt()


def _unterminated_key(lines: int) -> bytes:
    return f"-----BEGIN RSA {_KEY}-----\n".encode() + f"{_SECRET}\n".encode() * lines


@pytest.mark.parametrize("chunk", [1, 7, 65536])
def test_diagnostic_tail_keeps_key_state_from_before_window(chunk: int) -> None:
    data = _unterminated_key(40)
    result = _tail(data, limit=64, chunk=chunk)
    assert _SECRET not in result[0]
    assert result[0] == diagnostic_redaction.redact_secrets(data.decode())


@pytest.mark.parametrize("chunk", [1, 7, 65536])
def test_diagnostic_tail_resumes_after_key_end_outside_window(chunk: int) -> None:
    data = _unterminated_key(40) + f"-----END RSA {_KEY}-----\n通常の行\n".encode()
    result = _tail(data, limit=64, chunk=chunk)
    assert _SECRET not in result[0]
    assert result[0].endswith("通常の行\n")


def test_formatted_json_value_on_next_line_is_redacted() -> None:
    text = json.dumps({"password": _SECRET}, indent=2).replace('": "', '":\n    "')
    redacted = diagnostic_redaction.redact_secrets(text)
    assert _SECRET not in redacted
    assert json.loads(redacted) == {"password": diagnostic_redaction.REDACTED}


@pytest.mark.parametrize("separator", ["=", ":"])
def test_empty_assignment_keeps_next_log_line(separator: str) -> None:
    line = "ERROR: 最初の検査が失敗した"
    assert diagnostic_redaction.redact_secrets(f"EXAMPLE_TOKEN{separator}\n{line}") == f"EXAMPLE_TOKEN{separator}\n{line}"


@pytest.mark.parametrize("limit", [16 * 1024, 64 * 1024])
def test_diagnostic_tail_matches_whole_redaction_across_window(limit: int) -> None:
    data = ('{"password":' + "\n" * (limit * 3) + f'"{_SECRET}"}}\n通常の行\n').encode()
    assert _SECRET not in diagnostic_redaction.redact_secrets(data.decode())
    result = _tail(data, limit=limit)
    assert _SECRET not in result[0]
    assert result[0].endswith("通常の行\n")


@pytest.mark.parametrize("chunk", [1, 4096, 65536])
def test_diagnostic_tail_hides_key_with_long_header(chunk: int) -> None:
    header = f"-----BEGIN {'X' * 3000} {_KEY}-----\n".encode()
    data = header + f"{_SECRET}\n".encode() * 40
    assert _SECRET not in diagnostic_redaction.redact_secrets(data.decode())
    result = _tail(data, limit=64, chunk=chunk)
    assert _SECRET not in result[0]


@pytest.mark.parametrize("unit", ["bytes", "chars"])
def test_overflow_notice_respects_excerpt_limit(monkeypatch: pytest.MonkeyPatch, unit: Literal["bytes", "chars"]) -> None:
    monkeypatch.setattr(diagnostic_redaction, "RETAINED_BYTES", 100)
    tail = diagnostic_redaction.DiagnosticTail(40, unit=unit)
    tail.feed(f"{_SECRET}\n" * 10)
    result = tail.excerpt()
    assert _SECRET not in result.text
    assert result.omitted
    assert len(result.text.encode() if unit == "bytes" else result.text) <= 40


@pytest.mark.parametrize(
    ("prefix", "suffix"),
    [
        ("ghp_", "A" * 36),
        ("gho_", "A" * 36),
        ("ghu_", "A" * 36),
        ("ghs_", "A" * 36),
        ("ghr_", "A" * 76),
        ("github_pat_", "A" * 22 + "_" + "B" * 59),
        ("ghs_", "123_TkVWRVJfVkFMSUQ." + "A" * 400 + ".T1JfVVNBQkxF-x_y"),
    ],
)
def test_standalone_github_tokens_are_redacted_before_clipping(prefix: str, suffix: str) -> None:
    token = prefix + suffix
    oid = "f" * 40
    text = f"拒否: ({token}). {oid} /checkout/src.py"
    safe = f"拒否: ({diagnostic_redaction.REDACTED}). {oid} /checkout/src.py"
    assert diagnostic_redaction.redact_secrets(text) == safe
    assert diagnostic_redaction.redact_diagnostic_values({"text": [text]}) == {"text": [safe]}
    assert diagnostic_redaction.diagnostic_excerpt(text, prefix_chars=24) == safe[:24]
    tail = diagnostic_redaction.DiagnosticTail(70, unit="chars")
    tail.feed(text[:31])
    tail.feed(text[31:])
    assert tail.excerpt().text == safe[-70:]


def test_names_and_paths_that_do_not_have_token_shapes_remain() -> None:
    text = "ghp_ github_pat_input /tmp/ghs_example.py.txt br_ghp_" + "A" * 36
    assert diagnostic_redaction.redact_secrets(text) == text
