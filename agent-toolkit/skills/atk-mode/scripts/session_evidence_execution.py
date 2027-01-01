import json
import pathlib
import re
from typing import Any

import session_evidence_static
from agent_toolkit._common import shell_segments
from agent_toolkit._common.bash_invocations import BashInvocation
from agent_toolkit._common.codex_execution_inputs import (
    command_inputs,
    javascript_string,
    javascript_tokens,
)
from agent_toolkit._common.git_invocation import git_subcommand_tokens

__all__ = ["command_inputs"]

_SAVED = re.compile(r"atk-output-|agents-wait-|/tool-results/|/tasks/[^\s'\"]*\.output(?!\w)", re.ASCII)
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)*)?$")
_READ_COMMANDS = frozenset({"cat", "head", "nl", "tail"})
_PATH_WORD = re.compile(r"/|\.[A-Za-z0-9]{1,6}$")
_PROCESSORS = frozenset({"jq", "awk", "gawk", "cut", "sed"})


def continuation_handles(tool: str, text: str) -> set[tuple[str, int | str]]:
    keys = {"write_stdin": "session_id", "wait": "cell_id"}
    leaf = tool.rsplit("__", 1)[-1].rsplit(".", 1)[-1]
    values: list[tuple[str, Any]] = []
    if leaf in keys:
        try:
            inputs = json.loads(text)
        except ValueError:
            return set()
        if isinstance(inputs, dict):
            values.append((keys[leaf], inputs.get(keys[leaf])))
    elif leaf == "exec":
        matches = javascript_tokens(text)
        tokens = [match[0] for match in matches]
        for index in range(len(tokens) - 4):
            if tokens[index : index + 2] != ["tools", "."] or tokens[index + 2] not in keys:
                continue
            if tokens[index + 3 : index + 5] != ["(", "{"]:
                continue
            key = keys[tokens[index + 2]]
            cursor, depth, ambiguous = index + 5, 1, False
            found: list[Any] = []
            while cursor < len(tokens) and depth:
                token = tokens[cursor]
                if depth == 1 and (token == "[" or tokens[cursor : cursor + 3] == [".", ".", "."]):
                    ambiguous = True
                if depth == 1 and (token == key or javascript_string(token) == key) and tokens[cursor - 1] in {"{", ","}:
                    value = None
                    if cursor + 2 < len(tokens) and tokens[cursor + 1] == ":":
                        end = cursor + 2
                        while end < len(tokens) and tokens[end] not in {",", "}"}:
                            end += 1
                        if end > cursor + 2:
                            raw = text[matches[cursor + 2].start() : matches[end - 1].end()]
                            value = javascript_string(raw)
                            if value is None:
                                try:
                                    value = json.loads(raw)
                                except ValueError:
                                    value = None
                    found.append(value)
                depth += (token == "{") - (token == "}")
                cursor += 1
            if not depth and not ambiguous and len(found) == 1:
                values.append((key, found[0]))
    return {
        (key, value)
        for key, value in values
        if key == "session_id"
        and isinstance(value, int)
        and not isinstance(value, bool)
        or key == "cell_id"
        and isinstance(value, str)
    }


def command_execution_input(command: object) -> str:
    if isinstance(command, list):
        body = shell_segments.shell_c_argument([str(value) for value in command])
        if body is not None:
            return body
    return " ".join(map(str, command)) if isinstance(command, list) else str(command)


def read_operands(item: BashInvocation) -> list[str] | None:
    tokens = item.displayed_tokens
    name = pathlib.PurePosixPath(tokens[0]).name if tokens else ""
    git = git_subcommand_tokens(item.segment)
    if git is not None and git[0] == "show":
        return [
            path
            for word in tokens[len(tokens) - len(git[1]) :]
            if not word.startswith("-") and (path := word.partition(":")[2])
        ] or None
    if name not in _READ_COMMANDS and tokens[:2] != ("sed", "-n"):
        return None
    operands: list[str] = []
    skip_next = False
    for word in tokens[1:]:
        if skip_next:
            skip_next = False
            continue
        if name in {"head", "tail"} and word in {"-n", "-c", "--lines", "--bytes"}:
            skip_next = True
            continue
        if not word.startswith("-"):
            operands.append(word)
    if name == "sed":
        operands = operands[1:]
    paths = [word for word in operands if _PATH_WORD.search(word) or "$" in word]
    return None if not paths and any(stage for _, stage in item.pipelines) else paths


def command_file_inputs(name: str, args: tuple[str, ...]) -> list[str]:
    values: list[str] = []
    expression = name in {"sed", "awk", "gawk", "jq", "rg", "grep"}
    index = 0
    while index < len(args):
        value = args[index]
        if value == "--":
            values.extend(args[index + 1 + int(expression) :])
            return values
        if name in {"rg", "grep"} and value in {
            "-g",
            "--glob",
            "--iglob",
            "-t",
            "--type",
            "-T",
            "--type-not",
            "--encoding",
            "-m",
            "--max-count",
            "-A",
            "--after-context",
            "-B",
            "--before-context",
            "-C",
            "--context",
            "--include",
            "--exclude",
            "--exclude-dir",
            "--color",
            "--colors",
            "--sort",
            "--sortr",
        }:
            index += 2
            continue
        if name == "rg" and value == "-E":
            index += 2
            continue
        if name == "sed" and (script_option := re.fullmatch(r"-[nErzsub]*[ef](.*)", value)):
            expression = False
            index += 1 if script_option[1] else 2
            continue
        if name == "jq" and value in {"--arg", "--argjson", "--slurpfile", "--rawfile"}:
            index += 3
            continue
        if name == "jq" and value in {"--indent", "-L", "--library-path"}:
            index += 2
            continue
        if name == "jq" and value in {"--args", "--jsonargs"}:
            return []
        pattern_options = (
            {"-e", "--regexp", "-f", "--file"}
            if name in {"rg", "grep"}
            else {"-e", "--expression", "-f", "--file"}
            if name == "sed"
            else {"-f", "--file", "--from-file"}
            if name in {"jq", "awk", "gawk"}
            else set()
        )
        if value.partition("=")[0] in pattern_options:
            expression = False
            index += 1 if "=" in value else 2
            continue
        if value in {"-e", "--expression", "-f", "--file", "--from-file"} and expression:
            if name == "jq" and value == "-e":
                index += 1
                continue
            expression = False
            index += 2
            continue
        if value in {"-f", "-d", "--fields", "--delimiter"} and name == "cut":
            index += 2
            continue
        if (name in {"head", "tail"} and value in {"-n", "-c", "--lines", "--bytes"}) or (
            name in {"awk", "gawk"} and value in {"-F", "-v"}
        ):
            index += 2
            continue
        if value.startswith("-") and value != "-":
            index += 1
            continue
        if expression:
            expression = False
        else:
            values.append(value)
        index += 1
    return values


def processes_output(command: str) -> bool:
    saved_streams: dict[object, bool] = {}
    for item, variants in session_evidence_static.static_commands(command):
        if not item.variable_tokens:
            continue
        piped = any(stage for _, stage in item.pipelines)
        incoming = any(saved_streams.get(pipeline, False) for pipeline, stage in item.pipelines if stage)
        saved = False
        for words in variants:
            name = pathlib.PurePosixPath(words[0]).name
            args = words[1:]
            python = _PYTHON.fullmatch(name) is not None
            if "/managed-temp/" in words[0] and name.endswith(".py"):
                return True
            if python and (
                "-c" in args
                or item.stdin_text is not None
                or any("/managed-temp/" in value and value.endswith(".py") for value in args)
            ):
                return True
            if name in {"node", "nodejs"} and any(value in {"-e", "--eval"} for value in args):
                return True
            inputs = command_file_inputs(name, args)
            if item.stdin_path is not None and not piped:
                inputs.append(item.stdin_path)
            explicit = [value for value in inputs if value != "-"]
            direct_saved = any(_SAVED.search(value) for value in explicit)
            if (name in _PROCESSORS or python) and (direct_saved or (incoming and not explicit)):
                return True
            saved |= name not in {"printf", "echo"} and (direct_saved if explicit else incoming)
        saved_streams.update((pipeline, saved) for pipeline, _ in item.pipelines)
    return False
