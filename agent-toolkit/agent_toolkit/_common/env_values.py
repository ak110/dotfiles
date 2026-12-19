from __future__ import annotations

import base64
import json
import pathlib
import re
from collections.abc import Mapping

from agent_toolkit._common import runtime_environment
from agent_toolkit._common.rejection import Check

REFERENCE_PREFIX = "atk-env:"
MASK = "[REDACTED]"
GEMINI_KEYS = ("gemini_credits_api_key", "gemini_payg_api_key")
GEMINI_NOTICE = (
    "特典用のキーは前払い（Prepay）の請求先で作り、少額（最低5ドル）を入金して自動チャージを切ってください。"
    "同じ請求先のキーは1つの環境だけに登録してください。"
)
GEMINI_MIGRATION = "gemini_api_keyはgemini_credits_api_keyへ移したため、今後はgemini_credits_api_keyを使ってください。"
OBFUSCATED_PREFIX = "atk-obfuscated-v1:"
_OBFUSCATION_KEY = b"agent-toolkit-config"
SETTING_FILES = {
    "claude_credits_env": "claude-credits.env",
    "claude_payg_env": "claude-payg.env",
    "weekly_research_x_env": "x-api.env",
}
PROTECTED_ENV_NAMES = "protected_env_names"
PROTECTED_VALUES = "protected_values"
# 短い値は普通の語や番号にも一致し、関係のない出力まで伏せるため守らない。  # pyfltr: allow-comment
PROTECTED_MINIMUM_LENGTH = 8
# 1行1つのKEY=VALUEを難読化して端末の設定ファイルだけに置くキー。  # pyfltr: allow-comment
SECRET_LINE_KEYS = (*SETTING_FILES, PROTECTED_VALUES)
_VARIABLE_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_PROTECTED_NAME = r"[^\[\]=]+"
_ESCAPED_PAIR = re.compile(r"\\.", re.DOTALL)
_PATTERN_TOKEN = re.compile(r"\\.|\[\^?(?:\\.|[^\]\\])*\]|.", re.DOTALL)
_SPACES = r" \t\n\r\f\v"


def _mix(data: bytes) -> bytes:
    return bytes(byte ^ _OBFUSCATION_KEY[index % len(_OBFUSCATION_KEY)] for index, byte in enumerate(data))


def obfuscate(value: str) -> str:
    """設定ファイルに書く資格情報の値を、目視で読めない可逆な形にする。暗号としての保護は持たない。  pyfltr: allow-comment"""
    if not value or value.startswith(OBFUSCATED_PREFIX):
        return value
    return OBFUSCATED_PREFIX + base64.urlsafe_b64encode(_mix(value.encode("utf-8"))).decode("ascii")


def reveal(value: str) -> str:
    if not value.startswith(OBFUSCATED_PREFIX):
        return value
    try:
        return _mix(base64.urlsafe_b64decode(value.removeprefix(OBFUSCATED_PREFIX).encode("ascii"))).decode("utf-8")
    except (ValueError, UnicodeError) as error:
        raise ValueError("難読化した設定値を復元できない") from error


def _portable_token(token: str) -> str:
    """定義がPythonとJavaScriptで違う構文を、両方で同じ意味になる書き方へ替える。  pyfltr: allow-comment"""
    if token.startswith("["):
        if token in {"[]", "[^]"}:
            raise ValueError("[]の中に文字を書く")
        if "\\S" in _ESCAPED_PAIR.findall(token):
            raise ValueError("[]の中で「\\S」は使えない")
        return _ESCAPED_PAIR.sub(lambda match: _SPACES if match[0] == "\\s" else match[0], token)
    return {".": r"[^\n\r]", "$": r"(?![\s\S])", "\\s": f"[{_SPACES}]", "\\S": f"[^{_SPACES}]"}.get(token, token)


def portable_pattern(source: str) -> re.Pattern[str]:
    """Pythonとmodの両方で同じ意味になる正規表現だけを受け付ける。  pyfltr: allow-comment

    Claude CodeではJavaScript、Codexと設定の検査ではPythonが同じ正規表現を使うため、片方にしかない構文は拒否する。
    返す`pattern`は、`.`・`$`・`\\s`・`\\S`を両方で同じ意味になる書き方へ替えたもので、modにもこれを渡す。
    """
    for match in _ESCAPED_PAIR.finditer(source):
        if match[0][1:].isalnum() and not re.match(
            r"[dDwWsSbBnrtfv]|x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}", source[match.start() + 1 :]
        ):
            raise ValueError(f"「{match[0]}」は使えない")
    tokens = _PATTERN_TOKEN.findall(source)
    portable = "".join(map(_portable_token, tokens))
    outline = "".join("c" if len(token) > 1 else token for token in tokens)
    if match := re.search(r"\(\?(?!:|=|!|<=|<!)|[*+?}]\+|\{,", outline):
        raise ValueError(f"「{match[0]}」で始まる書き方は使えない")
    try:
        re.compile(source, re.ASCII)
        pattern = re.compile(portable, re.ASCII)
    except re.error as error:
        raise ValueError(f"正規表現として読めない: {error}") from error
    if pattern.fullmatch(""):
        raise ValueError("空の文字列にも合う正規表現は使えない")
    return pattern


def parse_names(text: str) -> tuple[str, ...]:
    """1行1つの環境変数名（正規表現も可）を返す。  pyfltr: allow-comment"""
    names: list[str] = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            portable_pattern(line)
        except ValueError as error:
            raise ValueError(f"{number}行目の環境変数名を直す: {error}") from error
        names.append(line)
    return tuple(dict.fromkeys(names))


def expression(value: str) -> str | None:
    """`/`で囲んだ値の中の正規表現を返し、文字どおりの値ならNoneを返す。  pyfltr: allow-comment"""
    return value[1:-1] if len(value) > 2 and value[0] == value[-1] == "/" else None


def parse_protected(text: str) -> dict[str, str]:
    """保護する値を読み、守れない短い値と使えない正規表現を拒否する。診断には値を含めない。  pyfltr: allow-comment"""
    values = parse(text, _PROTECTED_NAME)
    for name, value in values.items():
        source = expression(value)
        if source is not None:
            try:
                portable_pattern(source)
            except ValueError as error:
                raise ValueError(f"{name}の正規表現を直す: {error}") from error
        elif len(value) < PROTECTED_MINIMUM_LENGTH:
            raise ValueError(
                f"{name}の値が{PROTECTED_MINIMUM_LENGTH}文字に満たない。短い値は関係のない出力まで伏せるため登録できない"
            )
    return values


def parse(text: str, name_pattern: str = _VARIABLE_NAME) -> dict[str, str]:
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not separator or re.fullmatch(name_pattern, key) is None or "\0" in value:
            form = "KEY=VALUE" if name_pattern == _VARIABLE_NAME else "名前=値"
            raise ValueError(Check.MISTAKE.explain(f"{number}行目を{form}形式にする"))
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(Check.MISTAKE.explain(f"{number}行目の値を囲む引用符を閉じる"))
            value = value[1:-1]
        values[key] = value
    return values


def encode(values: Mapping[str, str]) -> str:
    return "\n".join(
        f"{key}=" + (f"'{value}'" if value != value.strip() or value.startswith(("'", '"')) else value)
        for key, value in values.items()
    )


def secret(name: str) -> bool:
    return any(word in name.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD"))


def parse_setting(key: str, value: str) -> dict[str, str]:
    return parse(value, _PROTECTED_NAME if key == PROTECTED_VALUES else _VARIABLE_NAME)


def _hidden(key: str, name: str, value: str) -> bool:
    return expression(value) is None if key == PROTECTED_VALUES else secret(name)


def public(key: str, value: str) -> str:
    if key in GEMINI_KEYS:
        return MASK if value else ""
    if key not in SECRET_LINE_KEYS:
        return value
    try:
        values = parse_setting(key, value)
    except ValueError:
        return "[設定値の書式が不正]"
    return encode({name: MASK if _hidden(key, name, text) and text else text for name, text in values.items()})


def restore(key: str, value: str, current: str) -> str:
    if key not in SECRET_LINE_KEYS:
        return value
    old, changed = parse_setting(key, current), parse_setting(key, value)
    for name, text in changed.items():
        if _hidden(key, name, text) and text == MASK:
            if name not in old:
                raise ValueError(f"{name}の保持する値がない。最新値を取得し直すか、新しい値を入力する")
            changed[name] = old[name]
    return encode(changed)


def reference(path: pathlib.Path, key: str) -> str:
    return REFERENCE_PREFIX + json.dumps([str(path), key], ensure_ascii=False)


def read(source: str) -> dict[str, str]:
    if source.startswith(REFERENCE_PREFIX):
        path, key = json.loads(source.removeprefix(REFERENCE_PREFIX))
        if value := runtime_environment.environment().get("AGENT_TOOLKIT_CONFIG_" + key.upper()):
            return parse(value)
        return parse(reveal(json.loads(pathlib.Path(path).read_text(encoding="utf-8")).get(key, "")))
    return parse(pathlib.Path(source).read_text(encoding="utf-8"))
