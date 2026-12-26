import re

_JS_TOKEN = re.compile(
    r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|[A-Za-z_$][\w$]*|\S",
    re.DOTALL,
)


_JS_ESCAPE = re.compile(
    r"\\(?:u\{(?P<point>[0-9A-Fa-f]+)\}|u(?P<unit>[0-9A-Fa-f]{4})|x(?P<byte>[0-9A-Fa-f]{2})|(?P<nul>0(?!\d))|(?P<char>[^ux\d]))"
    r"|(?P<invalid>\\)",
    re.DOTALL,
)
_JS_CONTROL = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\n": ""}


def _unescape(match: re.Match[str]) -> str:
    if match["invalid"]:
        raise ValueError("JavaScriptのエスケープが不正")
    if digits := match["point"] or match["unit"] or match["byte"]:
        return chr(int(digits, 16))
    return "\0" if match["nul"] else _JS_CONTROL.get(match["char"], match["char"])


def javascript_tokens(text: str) -> list[re.Match[str]]:
    return [match for match in _JS_TOKEN.finditer(text) if not match[0].startswith(("//", "/*"))]


def javascript_string(token: str) -> str | None:
    if len(token) < 2 or token[0] not in "\"'`" or token[-1] != token[0]:
        return None
    body = token[1:-1].replace("\r\n", "\n").replace("\r", "\n")
    if ("${" if token[0] == "`" else "\n") in re.sub(r"\\.", "", body, flags=re.DOTALL):
        return None
    try:
        return _JS_ESCAPE.sub(_unescape, body).encode("utf-16", "surrogatepass").decode("utf-16")
    except ValueError, OverflowError:
        return None


def command_inputs(tool: str, text: str) -> list[str]:
    return [row["command"] for row in command_input_observations(tool, text) if row["command"] is not None]


def command_input_observations(tool: str, text: str) -> list[dict[str, str | None]]:
    leaf = tool.rsplit("__", 1)[-1].rsplit(".", 1)[-1].casefold()
    if leaf != "exec":
        return [{"command": text, "input": text, "reason": None}]
    matches = javascript_tokens(text)
    tokens = [match[0] for match in matches]
    commands = []
    for index in range(len(tokens) - 3):
        if tokens[index : index + 4] != ["tools", ".", "exec_command", "("]:
            continue
        end = index + 4
        parentheses = 1
        while end < len(tokens) and parentheses:
            if tokens[end] == "(":
                parentheses += 1
            elif tokens[end] == ")":
                parentheses -= 1
            end += 1
        source = text[matches[index].start() : matches[end - 1].end()]
        observation = {"command": None, "input": source, "reason": "実行引数を静的に確定できない"}
        commands.append(observation)
        if index + 4 >= len(tokens) or tokens[index + 4] != "{":
            continue
        depth = 1
        cursor = index + 5
        ambiguous = False
        command_count = 0
        while cursor < len(tokens) and depth:
            token = tokens[cursor]
            if token == "{":
                depth += 1
            elif token == "}":
                depth -= 1
            if depth == 1 and tokens[cursor : cursor + 3] == [".", ".", "."]:
                ambiguous = True
            if depth == 1 and token == "[":
                ambiguous = True
            if (
                depth == 1
                and (token == "cmd" or javascript_string(token) == "cmd")
                and tokens[cursor - 1] in {"{", ",", "get", "set"}
                and cursor + 1 < len(tokens)
                and tokens[cursor + 1] in {",", "}", "("}
            ):
                ambiguous = True
            if (
                depth == 1
                and (token == "cmd" or javascript_string(token) == "cmd")
                and cursor + 2 < len(tokens)
                and tokens[cursor + 1] == ":"
            ):
                value = javascript_string(tokens[cursor + 2])
                command_count += 1
                if command_count > 1:
                    ambiguous = True
                if value is not None and cursor + 3 < len(tokens) and tokens[cursor + 3] in {",", "}"}:
                    observation["command"] = value
                    observation["reason"] = None
            cursor += 1
        if depth or ambiguous:
            observation["command"] = None
            observation["reason"] = "実行引数の閉じ位置または上書きを静的に確定できない"
    return commands
