from __future__ import annotations

import dataclasses
import datetime
import pathlib
import re
from collections.abc import Iterable, Iterator

from effect_candidate_classification import Observation

# 4要素目は開発バージョンの起動部分が付けるcommitの祖先数（例: 2.326.0.9995）。pyfltr: allow-comment
_VERSION = r"[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[-+][0-9A-Za-z.-]+)?"
DEVELOPMENT_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\.(?P<count>[0-9]+)\Z")
_PLUGIN_ROOT = re.compile(
    rf"(?P<package>agent-toolkit|agent-basics) plugin root:\s*"
    rf"(?P<root>(?:[A-Za-z]:[/\\]|/)[^<>\r\n]*?[/\\](?P<version>{_VERSION}))(?=[\s<]|$)"
)
_BASICS_RUNTIME = re.compile(
    r"^agent-basics plugin root:[ \t]*(?P<root>(?:[A-Za-z]:[/\\]|/)[^<>\r\n]+?)"
    rf"[ \t]*\r?\nagent-basics plugin version:[ \t]*(?P<version>{_VERSION})[ \t]*\r?$",
    re.MULTILINE,
)
_VERSION_COMPONENT = re.compile(_VERSION)
_PLUGIN_CALL = re.compile(
    rf"(?P<root>(?:[A-Za-z]:[/\\]|/).+?[/\\](?P<package>agent-toolkit|agent-basics|"
    rf"agents-server-plugin-root-shared-[A-Za-z0-9_-]+)[/\\](?P<version>{_VERSION}))"
    r"(?P<rest>[/\\].+)$"
)
_LAUNCHER = re.compile(r"起動部分:[ \t]*(?P<path>(?:[A-Za-z]:[/\\]|/)[^<>\r\n]*?)[ \t]*$", re.MULTILINE)
_SKILL = re.compile(r"(?P<package>agent-toolkit|agent-basics):(?P<name>[A-Za-z0-9_-]+)\Z")


@dataclasses.dataclass(frozen=True)
class RecordEvent:
    time: datetime.datetime
    location: str
    runtime_announcements: tuple[str, ...] = ()
    invoked_plugins: tuple[str, ...] = ()
    operated_paths: tuple[str, ...] = ()
    invoked_skills: tuple[str, ...] = ()
    reported_runtime: tuple[Runtime, ...] = ()


@dataclasses.dataclass(frozen=True)
class Runtime:
    package: str
    version: str
    root: str


def _prefix(path: str, root: str) -> str | None:
    clean = path.replace("\\", "/")
    prefix = root.replace("\\", "/").rstrip("/") + "/"
    if not clean.startswith(prefix):
        return None
    relative = clean[len(prefix) :]
    info = pathlib.PurePosixPath(relative)
    return info.as_posix() if relative and not info.is_absolute() and ".." not in info.parts else None


def _runtime(match: re.Match[str]) -> Runtime:
    package = match["package"]
    return Runtime(
        "agent-toolkit" if package.startswith("agents-server-plugin-root-shared-") else package,
        match["version"],
        match["root"],
    )


def observations(
    events: Iterable[RecordEvent],
    since: datetime.datetime,
    until: datetime.datetime,
    *,
    expected_paths: frozenset[str],
) -> Iterator[Observation]:
    runtimes: dict[str, Runtime] = {}
    for event in events:
        changes = list(event.reported_runtime)
        for body in event.runtime_announcements:
            changes.extend(_runtime(match) for match in _PLUGIN_ROOT.finditer(body))
            for notice in _BASICS_RUNTIME.finditer(body):
                root = notice["root"]
                if not _VERSION_COMPONENT.fullmatch(re.split(r"[/\\]", root)[-1]):
                    changes.append(Runtime("agent-basics", notice["version"], root))
            for notice in _LAUNCHER.finditer(body):
                if (found := _PLUGIN_CALL.fullmatch(notice["path"])) is not None:
                    changes.append(_runtime(found))
        operated = list(event.operated_paths)
        for operand in event.invoked_plugins:
            if (found := _PLUGIN_CALL.fullmatch(operand)) is not None:
                changes.append(_runtime(found))
                operated.append(operand)
        for runtime in changes:
            runtimes[runtime.package] = runtime
            if since <= event.time < until:
                yield Observation(event.time, runtime.version, runtime.package, event.location)
        if not since <= event.time < until:
            continue
        for package, runtime in runtimes.items():
            for value in operated:
                if (relative := _prefix(value, runtime.root)) is None:
                    continue
                path = relative if package.startswith("repo:") else f"{package}/{relative}"
                if path in expected_paths:
                    yield Observation(event.time, runtime.version, package, event.location, path)
        for value in event.invoked_skills:
            if (match := _SKILL.fullmatch(value)) is None or (runtime := runtimes.get(match["package"])) is None:
                continue
            skill_root = f"{runtime.package}/skills/{match['name']}/"
            for path in sorted(expected_paths):
                if path.startswith(skill_root):
                    yield Observation(event.time, runtime.version, runtime.package, event.location, path)
