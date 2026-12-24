import re
import typing

import yaml

if typing.TYPE_CHECKING:
    _SafeLoaderBase = yaml.SafeLoader
else:
    _SafeLoaderBase = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class _LiteralScalarLoader(_SafeLoaderBase):
    pass


def _construct_literal_scalar(loader: yaml.SafeLoader, node: yaml.Node) -> str:
    assert isinstance(node, yaml.ScalarNode)
    return loader.construct_scalar(node)


for _tag in (
    "tag:yaml.org,2002:bool",
    "tag:yaml.org,2002:int",
    "tag:yaml.org,2002:float",
    "tag:yaml.org,2002:null",
    "tag:yaml.org,2002:timestamp",
):
    _LiteralScalarLoader.add_constructor(_tag, _construct_literal_scalar)


_SIMPLE_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*): ([^\s\-?:,\[\]{}#&*!|>'\"%@`][^\t]*)")


def _simple_mapping(source: str, typed_keys: frozenset[str]) -> dict[str, str] | None:
    data: dict[str, str] = {}
    for line in source.split("\n"):
        match = _SIMPLE_LINE.fullmatch(line)
        if match is None:
            return None
        key, value = match.groups()
        if key in typed_keys or value != value.rstrip() or ": " in value or " #" in value or value.endswith(":"):
            return None
        data[key] = value
    return data


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse_frontmatter(text: str, *, typed_keys: frozenset[str] = frozenset()) -> tuple[dict[str, typing.Any], str] | None:
    text = text.removeprefix("\ufeff")
    if not text.startswith("---\n"):
        return None
    try:
        end = text.index("\n---\n", 3)
    except ValueError:
        return None
    frontmatter_source = text[4:end]
    if (simple := _simple_mapping(frontmatter_source, typed_keys)) is not None:
        return simple, text[end + len("\n---\n") :]
    try:
        literal = yaml.load(frontmatter_source, Loader=_LiteralScalarLoader)
        typed = (
            yaml.load(frontmatter_source, Loader=_SafeLoaderBase)
            if isinstance(literal, dict) and typed_keys & literal.keys()
            else literal
        )
    except yaml.YAMLError:
        return None
    if not frontmatter_source.strip():
        literal, typed = {}, {}
    if not isinstance(literal, dict) or not isinstance(typed, dict):
        return None
    data = {key: (typed.get(key) if key in typed_keys else value) for key, value in literal.items()}
    body = text[end + len("\n---\n") :]
    return data, body


def serialize_frontmatter(data: typing.Mapping[str, typing.Any], body: str) -> str:
    dumped = yaml.safe_dump(dict(data), sort_keys=False, allow_unicode=True, default_flow_style=False)
    return f"---\n{dumped}---\n{body}"
