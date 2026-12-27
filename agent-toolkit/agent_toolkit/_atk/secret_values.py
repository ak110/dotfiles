r"""正規表現はmodのJavaScriptでも同じ意味になるよう、両方で同じ構文（`\w`・`\s`・フラグを使わない）に限る。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import base64
import binascii
import bisect
import dataclasses
import html
import json
import os
import pathlib
import re
import urllib.parse
from collections.abc import Iterator, Mapping
from typing import Any, TypedDict

from agent_toolkit._atk import config_settings
from agent_toolkit._common import (
    diagnostic_redaction,
    env_values,
    json_lines,
    message_format,
    runtime_environment,
    storage_locations,
)

MINIMUM_LENGTH = env_values.PROTECTED_MINIMUM_LENGTH
_MAX_FILE_BYTES = 1024 * 1024

PRIVATE_KEY_NAME = "秘密鍵"
CREDENTIAL_NAME = "認証に使う名前に続く長い値"
_BREAK = r"(?:\\[nr]|[ \t\r\n]|[0-9]+[\t→])+"
_PRIVATE_KEY = (
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    rf"(?:{_BREAK}[A-Za-z-]+: [A-Za-z0-9,-]+)*(?:{_BREAK}[A-Za-z0-9+/=]{{30,}})+"
    rf"(?:(?:{_BREAK}[A-Za-z0-9+/=]{{1,29}})?{_BREAK}-----END [A-Z0-9 ]*PRIVATE KEY-----)?"
)
# 試験コードのダミーのキーまで伏せると、表示と編集が止まるため除く。 pyfltr: allow-comment(判断の理由)
_SAMPLE_WORDS = "|".join(
    "".join(f"[{char.upper()}{char}]" for char in word) for word in ("test", "example", "dummy", "sample", "fake")
)
_NOT_SAMPLE = f"(?![A-Za-z0-9_.-]*(?:{_SAMPLE_WORDS}))"
_START = r"(?<![A-Za-z0-9_-])"
_MIXED = r"(?=[A-Za-z0-9_-]*[0-9])(?=[A-Za-z0-9_-]*[A-Z])(?=[A-Za-z0-9_-]*[a-z])"
_SLASH = r"\\?/"
_WEBHOOK_START = rf"(?<![A-Za-z0-9-])(?:https?:{_SLASH}{_SLASH})?"
_WEBHOOK_SAMPLE = rf"(?:{_SAMPLE_WORDS}|[Xx]{{4}})"
_NOT_SAMPLE_PATH = rf"(?!(?:[A-Za-z0-9_-]|{_SLASH})*{_WEBHOOK_SAMPLE})"
_QUERY = r"(?:[A-Za-z0-9%&=;:+,.~_/?@!$*-]|\\/|\\u0026)*"
# 先頭の字句を先に見るのは、後ろの条件を全ての位置で試すと、5MBのbase64の検査に4分以上かかるため。
# pyfltr: allow-comment(判断の理由)
PATTERNS = (
    ("AnthropicのAPIキー", r"(?=sk-ant-)" + _START + _NOT_SAMPLE + r"sk-ant-[a-z0-9]+-[A-Za-z0-9_-]{20,}"),
    ("OpenAIのAPIキー", r"(?=sk-)" + _START + _NOT_SAMPLE + r"sk-(?!ant-)" + _MIXED + r"[A-Za-z0-9_-]{32,}"),
    ("GitHubのトークン", r"(?=gh[oprsu]_|github_pat_)" + _NOT_SAMPLE + diagnostic_redaction.GITHUB_TOKEN.pattern),
    (
        "GitLabのトークン",
        r"(?=gl[a-z]+-)"
        + _START
        + _NOT_SAMPLE
        + r"gl(?:pat|dt|rt|cbt|ptt|soat|ft|agent|oas)-(?=[A-Za-z0-9_-]*[0-9A-Z])[A-Za-z0-9_-]{20,}"
        + r"(?:\.[0-9a-z]{2}\.[0-9a-z]{7,})?",
    ),
    ("GoogleのAPIキー", r"(?=AIza)" + _START + _NOT_SAMPLE + r"AIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"),
    # URLを知る人は誰でも投稿できるため、末尾の秘密の部分を含むURLごと伏せる。 pyfltr: allow-comment(判断の理由)
    (
        "SlackのWebhook URL",
        _WEBHOOK_START
        + rf"hooks\.slack\.com{_SLASH}(?:services|workflows|triggers){_SLASH}"
        + _NOT_SAMPLE_PATH
        + rf"(?:[A-Za-z0-9_-]+{_SLASH})+(?=[0-9]*[A-Za-z])[A-Za-z0-9]{{16,}}",
    ),
    (
        "DiscordのWebhook URL",
        _WEBHOOK_START
        + rf"discord(?:app)?\.com{_SLASH}api{_SLASH}(?:v[0-9]+{_SLASH})?webhooks{_SLASH}"
        + _NOT_SAMPLE_PATH
        + rf"[0-9]+{_SLASH}[A-Za-z0-9_-]{{40,}}",
    ),
    (
        "Power AutomateのWebhook URL",
        rf"https:{_SLASH}{_SLASH}[A-Za-z0-9.-]+\.(?:logic\.azure\.(?:com|us|cn)|api\.powerplatform\.com)(?::[0-9]+)?{_SLASH}"
        + _QUERY
        + r"(?:[?&;]|\\u0026)sig="
        + f"(?![A-Za-z0-9%_-]*{_WEBHOOK_SAMPLE})"
        + r"[A-Za-z0-9%_-]{20,}",
    ),
)

_NUMBER = re.compile(r"[+-]?[0-9][0-9.,:_-]*(?:[eE][+-]?[0-9]+)?")
_WORDS = re.compile(r"[A-Za-z]{1,19}(?:[ ._-][A-Za-z]{1,19})*")
_EMAIL = re.compile(r"[^@\s:/]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_REFERENCE = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?")
_PATH = re.compile(r"(?:~|\.{1,2}|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|%[A-Za-z_][A-Za-z0-9_]*%|[A-Za-z]:)[\\/]|\\\\")
_FILE = re.compile(r"[A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)+\.[a-z]{2,5}")
_IRREGULAR = re.compile(r"(?=[!-~]*[0-9])(?=[!-~]*[A-Za-z])[!-~]{20,}")
_KEY_END = re.compile(r"([A-Za-z0-9_.-]+)[\"']?[ \t]*$")
_DOUBLE_QUOTED = re.compile(r'"((?:\\.|[^"\\])*)"')
# Windowsの環境変数名は大文字と小文字を区別しない。 pyfltr: allow-comment(外部制約)
_NAME_FLAGS = re.IGNORECASE if os.name == "nt" else re.NOFLAG
_OPENSSH_HEADER = "b3BlbnNzaC1rZXktdjE"


def marker(name: str) -> str:
    return f"{message_format.SECRET_MARKER_PREFIX}{name}]"


@dataclasses.dataclass(frozen=True)
class Catalog:
    values: tuple[tuple[str, str], ...] = dataclasses.field(repr=False)
    expressions: tuple[tuple[str, str], ...] = ()
    states: Mapping[str, str] = dataclasses.field(default_factory=dict)
    problems: tuple[str, ...] = ()

    def patterns(self) -> tuple[tuple[str, str], ...]:
        return (*self.expressions, *PATTERNS)

    def markers(self) -> frozenset[str]:
        names = (PRIVATE_KEY_NAME, CREDENTIAL_NAME, *(name for name, _ in self.values), *(name for name, _ in self.patterns()))
        return frozenset(marker(name) for name in names)


def _ordinary(value: str) -> bool:
    if len(value) < MINIMUM_LENGTH or any(pattern.fullmatch(value) for pattern in (_NUMBER, _WORDS, _EMAIL, _REFERENCE)):
        return True
    if _PATH.match(value) or _FILE.fullmatch(value):
        return True
    return value.startswith("/") and os.path.exists("/" + value.split("/")[1])


def _read(path: pathlib.Path) -> str | None:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


def _unquoted(value: str) -> tuple[str, ...]:
    if match := _DOUBLE_QUOTED.match(value):
        try:
            return (json.loads(match[0]),)
        except ValueError:
            return (match[1],)
    if value.startswith("'") and (end := value.find("'", 1)) > 0:
        return (value[1:end],)
    # 空白に続く「#」は、.pypircでは値の一部、ほかの形式ではコメントなので、両方の読み方を守る。
    # pyfltr: allow-comment(外部制約)
    return (value, re.split(r"[ \t]+[#;]", value, maxsplit=1)[0])


def assignments(text: str) -> Iterator[tuple[str, str]]:
    for line in json_lines.split_lines(text):
        line = line.strip()
        if line.startswith(("#", ";")):
            continue
        # npmの`//host:4873/:_authToken=値`の「:」で区切らないよう、空白の続く「:」か「=」を先に探す。
        # pyfltr: allow-comment(外部制約)
        separator = re.search(r":[ \t]|=", line) or re.search(":", line)
        key = _KEY_END.search(line[: separator.start()]) if separator else None
        if separator is None or key is None:
            continue
        for value in _unquoted(re.sub(r"^!!\w+[ \t]+", "", line[separator.end() :].strip())):
            yield key[1], value


def _json_strings(value: Any, name: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _json_strings(item, key)
    elif isinstance(value, list):
        for item in value:
            yield from _json_strings(item, name)
    elif isinstance(value, str):
        yield name, value


def _credential_values(text: str) -> Iterator[tuple[str, str]]:
    try:
        pairs = list(_json_strings(json.loads(text)))
    except ValueError:
        pairs = list(assignments(text))
    for name, value in pairs:
        if env_values.secret(name):
            yield name, value
        elif name in {"auth", "_auth"}:
            yield name, value
            try:
                yield name, base64.b64decode(value, validate=True).decode("utf-8").partition(":")[2]
            except binascii.Error, UnicodeError:
                continue


def _git_credentials(text: str) -> Iterator[tuple[str, str]]:
    for line in text.splitlines():
        if password := urllib.parse.urlsplit(line.strip()).password:
            yield "password", password
            yield "password", urllib.parse.unquote(password)


def _ssh_key_lines(text: str) -> Iterator[tuple[str, str]]:
    if "PRIVATE KEY-----" not in text.partition("\n")[0]:
        return
    for line in text.splitlines():
        if len(line) >= 16 and not line.startswith(("-----", _OPENSSH_HEADER)) and ":" not in line:
            yield "", line


def _credential_files(environ: Mapping[str, str]) -> Iterator[tuple[pathlib.Path, Any]]:
    home = storage_locations.home()
    config = storage_locations.user_directory("XDG_CONFIG_HOME", ".config")
    roaming = storage_locations.user_directory("APPDATA", "AppData/Roaming")
    for path in (
        pathlib.Path(environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / ".credentials.json",
        pathlib.Path(environ.get("CODEX_HOME") or home / ".codex") / "auth.json",
        home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
        config / "gh" / "hosts.yml",
        roaming / "GitHub CLI" / "hosts.yml",
        config / "glab-cli" / "config.yml",
        storage_locations.local_app_data() / "glab-cli" / "config.yml",
        home / ".npmrc",
        home / ".pypirc",
        home / ".docker" / "config.json",
    ):
        yield path, _credential_values
    yield home / ".git-credentials", _git_credentials
    try:
        keys = sorted((home / ".ssh").iterdir())
    except OSError:
        keys = []
    for path in keys:
        yield path, _ssh_key_lines


def _file_label(path: pathlib.Path) -> str:
    home = storage_locations.home()
    return f"~/{path.relative_to(home).as_posix()}" if path.is_relative_to(home) else str(path)


def collect() -> Catalog:
    environ = runtime_environment.environment()
    names: dict[str, str] = {}
    expressions: list[tuple[str, str]] = []
    problems: list[str] = []
    states: dict[str, str] = {}

    def add(name: str, value: str, *, automatic: bool = True) -> str:
        value = value.strip()
        if len(value) < MINIMUM_LENGTH:
            return "short" if value else "unset"
        if automatic and _ordinary(value):
            return "ordinary"
        names.setdefault(value, name)
        return "protected"

    def show(name: str, state: str) -> None:
        if states.get(name) != "protected":
            states[name] = state

    local: dict[str, str] = {}
    shared: dict[str, str] = {}
    try:
        local = config_settings.local_setting_strings(config_settings.load_config_strict())
    except ValueError:
        problems.append("atk config")
    try:
        if (shared_path := config_settings.shared_settings_path()) is not None:
            shared = config_settings.load_shared_settings(shared_path)
    except ValueError, OSError:
        problems.append("atk configの共有設定")

    def setting(key: str) -> str:
        return config_settings.raw_mutable_setting(key, local=local, shared=shared)

    try:
        for name, value in env_values.parse_protected(setting(env_values.PROTECTED_VALUES)).items():
            if (source := env_values.expression(value)) is not None:
                expressions.append((name, env_values.portable_pattern(source).pattern))
            else:
                add(name, value, automatic=False)
    except ValueError:
        problems.append(env_values.PROTECTED_VALUES)
    home_env: list[tuple[str, str]] = []
    try:
        home_env = list(assignments(_read(storage_locations.home() / ".env") or ""))
    except OSError:
        problems.append("~/.env")
    try:
        registered = env_values.parse_names(setting(env_values.PROTECTED_ENV_NAMES))
    except ValueError:
        registered = ()
        problems.append(env_values.PROTECTED_ENV_NAMES)
    available = {**dict(home_env), **environ}
    for source in registered:
        exact = source in available or re.fullmatch(r"[A-Za-z0-9_]+", source) is not None
        pattern = re.escape(source) if exact else env_values.portable_pattern(source).pattern
        matched = [name for name in available if re.fullmatch(pattern, name, re.ASCII | _NAME_FLAGS)]
        for name in matched or [source]:
            show(source if exact else name, add(name, available.get(name, ""), automatic=not exact))
    for variables in (environ.items(), home_env):
        for name, value in variables:
            if env_values.secret(name) and (state := add(name, value)) != "unset":
                show(name, state)
    for key in env_values.GEMINI_KEYS:
        add(key, setting(key))
    for key in env_values.SETTING_FILES:
        try:
            values = env_values.parse(setting(key))
        except ValueError:
            problems.append(key)
            continue
        for name, value in values.items():
            if env_values.secret(name):
                add(name, value)
    for path, extract in _credential_files(environ):
        label = _file_label(path)
        try:
            text = _read(path)
            for name, value in extract(text) if text else ():
                add(f"{label} {name}".rstrip(), value)
        except OSError, ValueError:
            problems.append(label)
    return Catalog(
        values=tuple(sorted(((name, value) for value, name in names.items()), key=lambda item: -len(item[1]))),
        expressions=tuple(expressions),
        states=states,
        problems=tuple(problems),
    )


def _written_forms(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys((value, json.dumps(value, ensure_ascii=False)[1:-1], html.escape(value, quote=False))))


def redact(text: str, catalog: Catalog) -> str:
    text = re.sub(_PRIVATE_KEY, marker(PRIVATE_KEY_NAME), text)
    for name, value in catalog.values:
        for form in _written_forms(value):
            text = text.replace(form, marker(name))
    for name, source in catalog.patterns():
        replacement = marker(name)
        text = re.sub(
            source, lambda match, new=replacement: new if len(match[0]) >= MINIMUM_LENGTH else match[0], text, flags=re.ASCII
        )
    return text


def _irregular(value: str) -> bool:
    return _IRREGULAR.fullmatch(value) is not None and not _ordinary(value)


def _written_credentials(text: str) -> set[str]:
    return {value for value in diagnostic_redaction.credential_values(text) if _irregular(value)}


_JSON_TOKEN = re.compile(r'(?P<str>"(?:\\.|[^"\\])*")|(?P<num>-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)')
_JSON_ESCAPE = re.compile(r"\\(?:u[0-9A-Fa-f]{4}|.)")


def _redact_plain_for_storage(text: str, catalog: Catalog) -> str:
    text = redact(text, catalog)
    while found := _written_credentials(text):
        for value in sorted(found, key=len, reverse=True):
            text = text.replace(value, marker(CREDENTIAL_NAME))
    return text


def _is_valid_json(text: str) -> bool:
    body = text.removeprefix("\ufeff")
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    return isinstance(parsed, (dict, list))


def _json_escape_marker(name: str) -> str:
    return json.dumps(marker(name), ensure_ascii=False)[1:-1]


def _is_json_key(text: str, end: int) -> bool:
    length = len(text)
    while end < length and text[end] in " \t\r\n":
        end += 1
    return end < length and text[end] == ":"


def _align_json_string_spans(body: str, spans: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    if "\\" not in body:
        return spans
    escapes = [(m.start(), m.end()) for m in _JSON_ESCAPE.finditer(body)]
    if not escapes:
        return spans
    ends = [end for _, end in escapes]
    aligned: list[tuple[int, int, str]] = []
    for start, end, replacement in spans:
        i = bisect.bisect_right(ends, start)
        if i < len(escapes) and escapes[i][0] < start < escapes[i][1]:
            start = escapes[i][0]
        j = bisect.bisect_right(ends, end)
        if j < len(escapes) and escapes[j][0] < end < escapes[j][1]:
            end = escapes[j][1]
        aligned.append((start, end, replacement))
    return aligned


def _collect_literal_spans(
    body: str, offset: int, catalog: Catalog, extra: tuple[str, ...], *, is_string: bool
) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for name, value in catalog.values:
        rep = _json_escape_marker(name) if is_string else marker(name)
        for form in _written_forms(value):
            pos = 0
            while (found := body.find(form, pos)) != -1:
                spans.append((offset + found, offset + found + len(form), rep))
                pos = found + len(form)
    cred_rep = _json_escape_marker(CREDENTIAL_NAME) if is_string else marker(CREDENTIAL_NAME)
    for value in extra:
        pos = 0
        while (found := body.find(value, pos)) != -1:
            spans.append((offset + found, offset + found + len(value), cred_rep))
            pos = found + len(value)
    return spans


def _apply_merged_spans(token: str, token_start: int, spans: list[tuple[int, int, str]], *, is_string: bool) -> str:
    if not spans:
        return token
    body = token[1:-1] if is_string else token
    body_start = token_start + 1 if is_string else token_start
    relative = [(start - body_start, end - body_start, replacement) for start, end, replacement in spans]
    aligned = _align_json_string_spans(body, relative) if is_string else relative
    aligned.sort(key=lambda item: (item[0], -item[1]))
    merged: list[tuple[int, int, str]] = []
    for start, end, replacement in aligned:
        if merged and start < merged[-1][1]:
            prev_start, prev_end, prev_rep = merged[-1]
            merged[-1] = (prev_start, max(prev_end, end), prev_rep)
        else:
            merged.append((start, end, replacement))
    parts: list[str] = []
    pos = 0
    for start, end, replacement in merged:
        parts.append(body[pos:start])
        parts.append(replacement)
        pos = end
    parts.append(body[pos:])
    replaced = "".join(parts)
    if replaced == body:
        return token
    return f'"{replaced}"' if is_string else json.dumps(replaced, ensure_ascii=False)


def _redact_json_preserving_syntax(text: str, catalog: Catalog) -> str:
    tokens = list(_JSON_TOKEN.finditer(text))
    ends = [tok.end() for tok in tokens]
    is_key = [tok.lastgroup == "str" and _is_json_key(text, tok.end()) for tok in tokens]
    overrides: dict[int, str] = {}
    inner_spans: dict[int, list[tuple[int, int, str]]] = {}

    patterns: tuple[tuple[str, str, int], ...] = (
        (PRIVATE_KEY_NAME, _PRIVATE_KEY, 0),
        *((name, source, MINIMUM_LENGTH) for name, source in catalog.patterns()),
    )
    for name, source, min_len in patterns:
        quoted = json.dumps(marker(name), ensure_ascii=False)
        escaped = _json_escape_marker(name)
        for match in re.finditer(source, text, flags=re.ASCII):
            if len(match[0]) < min_len:
                continue
            idx = bisect.bisect_right(ends, match.start())
            overlapping: list[int] = []
            while idx < len(tokens) and tokens[idx].start() < match.end():
                overlapping.append(idx)
                idx += 1
            if not overlapping:
                continue
            if len(overlapping) == 1:
                only = overlapping[0]
                tok = tokens[only]
                if tok.lastgroup == "str" and tok.start() + 1 <= match.start() and match.end() <= tok.end() - 1:
                    inner_spans.setdefault(only, []).append((match.start(), match.end(), escaped))
                else:
                    overrides.setdefault(only, quoted)
                continue
            # 複数トークンにまたがる一致では、重なる全ての値トークンを伏せてJSONの組を保つ。
            # pyfltr: allow-comment(判断の理由)
            targets = [i for i in overlapping if not is_key[i]] or overlapping
            for target in targets:
                overrides.setdefault(target, quoted)

    extra = tuple(sorted(_written_credentials(redact(text, catalog)), key=len, reverse=True))
    parts: list[str] = []
    pos = 0
    for idx, tok in enumerate(tokens):
        parts.append(text[pos : tok.start()])
        if idx in overrides:
            parts.append(overrides[idx])
        else:
            is_string = tok.lastgroup == "str"
            body = tok[0][1:-1] if is_string else tok[0]
            offset = tok.start() + 1 if is_string else tok.start()
            spans = [*inner_spans.get(idx, ()), *_collect_literal_spans(body, offset, catalog, extra, is_string=is_string)]
            parts.append(_apply_merged_spans(tok[0], tok.start(), spans, is_string=is_string))
        pos = tok.end()
    parts.append(text[pos:])
    return "".join(parts)


def redact_for_storage(text: str, catalog: Catalog) -> str:
    masked = _redact_plain_for_storage(text, catalog)
    if masked == text or not _is_valid_json(text) or _is_valid_json(masked):
        return masked
    return _redact_json_preserving_syntax(text, catalog)


def redact_tree(value: Any, catalog: Catalog) -> Any:
    if isinstance(value, str):
        return redact(value, catalog)
    if isinstance(value, dict):
        return {key: redact_tree(item, catalog) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_tree(item, catalog) for item in value]
    return value


def general_rules() -> dict[str, Any]:
    return {
        "minimumLength": MINIMUM_LENGTH,
        "blocks": [{"marker": marker(PRIVATE_KEY_NAME), "source": _PRIVATE_KEY}],
        "patterns": [{"marker": marker(name), "source": source} for name, source in PATTERNS],
    }


def exported(catalog: Catalog) -> dict[str, Any]:
    return {
        **general_rules(),
        "values": [{"marker": marker(name), "value": form} for name, value in catalog.values for form in _written_forms(value)],
        "patterns": [{"marker": marker(name), "source": source} for name, source in catalog.patterns()],
        "problems": list(catalog.problems),
    }


class _NameState(TypedDict):
    name: str
    state: str


class Screen(TypedDict):
    names: list[_NameState]
    problems: list[str]


def screen(catalog: Catalog) -> Screen:
    states = dict(catalog.states) | {name: "protected" for name, _ in (*catalog.values, *catalog.expressions)}
    return {
        "names": [{"name": name, "state": states[name]} for name in sorted(states, key=str.casefold)],
        "problems": list(catalog.problems),
    }
