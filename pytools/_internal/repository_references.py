import pathlib
import re

PLUGIN_PREFIX = "agent-" + "toolkit"
SOURCE_SUFFIXES = frozenset({".json", ".md", ".py"})
_BOUNDARY = r"(?<![A-Za-z0-9_:-])"

SKILL_INVOCATION_PATTERN = re.compile(rf"{_BOUNDARY}{PLUGIN_PREFIX}:([A-Za-z0-9][A-Za-z0-9_-]*)")
SKILL_PATH_PATTERN = re.compile(rf"{_BOUNDARY}{PLUGIN_PREFIX}/skills/[A-Za-z0-9][A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*/?")
QUALIFIED_RESOURCE_PATTERN = re.compile(
    rf"{_BOUNDARY}{PLUGIN_PREFIX}:(/?[A-Za-z0-9_-]+/[A-Za-z0-9_./-]+\.md)(?![A-Za-z0-9_./-])"
)
PYTHON_PATH_PATTERN = re.compile(
    rf"{_BOUNDARY}{PLUGIN_PREFIX}/(?:scripts|agent_toolkit)/" r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.py"
)
QUALIFIED_RESOURCE_TARGET_PATTERN = re.compile(rf"{PLUGIN_PREFIX}/[A-Za-z0-9_-]+/[A-Za-z0-9_./-]+\.md")
_PATTERNS = (SKILL_INVOCATION_PATTERN, SKILL_PATH_PATTERN, QUALIFIED_RESOURCE_PATTERN, PYTHON_PATH_PATTERN)
_TARGET_PATTERNS = (SKILL_PATH_PATTERN, PYTHON_PATH_PATTERN, QUALIFIED_RESOURCE_TARGET_PATTERN)


def is_reference_source(path: pathlib.PurePath) -> bool:
    return path.suffix in SOURCE_SUFFIXES


def mentions_reference(text: str) -> bool:
    return any(pattern.search(text) for pattern in _PATTERNS)


def is_reference_target(path: str) -> bool:
    return any(pattern.fullmatch(path) for pattern in _TARGET_PATTERNS)
