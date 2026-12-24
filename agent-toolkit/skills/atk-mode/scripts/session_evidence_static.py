import itertools
import re
from collections.abc import Iterator

from agent_toolkit._common.bash_invocations import BashInvocation, extract_bash_effects
from agent_toolkit._common.bash_tokens import bash_substitution

_RANGE = re.compile(r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?$")
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
_OTHER_SUPPLIERS = frozenset({"read", "mapfile", "readarray", "declare", "local", "export", "readonly"})

type _Unit = tuple[str, str]
type _Supplies = dict[str, list[tuple[tuple[object, ...], str]]]


def _units(source: str) -> list[_Unit]:
    units: list[_Unit] = []
    quote = ""
    index = 0
    while index < len(source):
        char = source[index]
        if quote != "'" and char == "\\" and index + 1 < len(source):
            escaped = source[index + 1]
            kept = char if quote and escaped not in '$`"\\\n' else ""
            units.append(("text", kept + escaped.strip("\n")))
            index += 2
        elif char == quote:
            quote = ""
            index += 1
        elif not quote and char in "\"'":
            quote = char
            index += 1
        elif quote != "'" and (variable := _VARIABLE.match(source, index)) is not None:
            units.append(("variable", variable[1] or variable[2]))
            index = variable.end()
        elif quote != "'" and (char == "`" or source.startswith(("$(", "${"), index)):
            _, end = bash_substitution(source, index)
            units.append(("text", source[index:end]))
            index = end
        else:
            units.append((char if not quote and char in "{,}" else "text", char))
            index += 1
    return units


def _braces(units: list[_Unit]) -> list[list[_Unit]]:
    for start, (kind, _) in enumerate(units):
        if kind != "{":
            continue
        depth = 0
        choices: list[list[_Unit]] = [[]]
        for end in range(start + 1, len(units)):
            kind = units[end][0]
            if kind == "}" and not depth:
                break
            depth += (kind == "{") - (kind == "}")
            if kind == "," and not depth:
                choices.append([])
            else:
                choices[-1].append(units[end])
        else:
            return [units]
        if len(choices) == 1:
            values = _range("".join(text for _, text in choices[0]))
            if values is None:
                continue
            choices = [[("text", value)] for value in values]
        return [expanded for choice in choices for expanded in _braces([*units[:start], *choice, *units[end + 1 :]])]
    return [units]


def _range(body: str) -> list[str] | None:
    bounds = _RANGE.fullmatch(body)
    if bounds is None:
        return None
    start, end = int(bounds[1]), int(bounds[2])
    step = abs(int(bounds[3] or 1)) or 1
    step = step if start <= end else -step
    sequence = range(start, end + (1 if step > 0 else -1), step)
    width = max(len(bounds[1].lstrip("-")), len(bounds[2].lstrip("-")))
    padded = bounds[1].lstrip("-").startswith("0") or bounds[2].lstrip("-").startswith("0")
    return [str(value).zfill(width + int(value < 0)) if padded else str(value) for value in sequence]


def _expand(source: str, supplies: _Supplies, scope: tuple[object, ...], visiting: frozenset[str] = frozenset()) -> list[str]:
    results: list[str] = []
    for units in _braces(_units(source)):
        parts: list[list[str]] = []
        for kind, text in units:
            if kind != "variable":
                parts.append([text])
                continue
            supplied = [value for origin, value in supplies.get(text, ()) if scope[: len(origin)] == origin]
            values = (
                []
                if text in visiting
                else [value for item in supplied for value in _expand(item, supplies, scope, visiting | {text})]
            )
            parts.append(values or [f"${text}"])
        results.extend("".join(choice) for choice in itertools.product(*parts))
    return list(dict.fromkeys(results))


def static_commands(command: str) -> Iterator[tuple[BashInvocation, list[tuple[str, ...]]]]:
    supplies: _Supplies = {}
    seen: set[int] = set()
    for item in extract_bash_effects(command):
        for binding in item.bindings:
            if id(binding) not in seen:
                seen.add(id(binding))
                supplies.setdefault(binding.name, []).extend((item.cwd_scope, source) for source in binding.sources)
        name = item.variable_tokens[0] if item.variable_tokens else ""
        changed = item.variable_tokens[1:] if name in _OTHER_SUPPLIERS else (name,) if "+=" in name else ()
        for word in changed:
            supplies.pop(word.partition("=")[0].rstrip("+"), None)
        yield item, list(itertools.product(*(_expand(source, supplies, item.cwd_scope) for source in item.sources)))
