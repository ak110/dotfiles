from __future__ import annotations

import re
from typing import Any

import session_evidence_execution

COMMAND = re.compile(
    r"""^\s*["']?(?:[a-z]:[\\/][^"'|;\r\n]*?[\\/])?(?:pwsh|powershell)\.exe["']?\s+"""
    r"(?:(?:-NoProfile|-NoLogo|-NonInteractive|-STA|-MTA|-(?:ExecutionPolicy|WindowStyle)\s+\w+)\s+)*-Command\s+",
    re.IGNORECASE,
)
_POWERSHELL_TOKEN = re.compile(
    r"""#[^\r\n]*|\$[\w:]+\s*=|'(?:''|[^'])*'|"(?:`.|""|[^"`])*"|[;|&(){}\r\n,]|[^\s;|&(){}'",]+|['"]"""
)


def definition_reads(script: str, original: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    script = re.sub(r"`\r?\n", "", script.strip())
    if len(script) >= 2 and script[0] in {"'", '"'} and script[-1] == script[0]:
        script = script[1:-1]
    reads: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    commands: list[list[str]] = [[]]
    outer: list[list[str]] = []
    for token in _POWERSHELL_TOKEN.findall(script):
        if token.startswith("#") or token == ",":
            continue
        if token.startswith('"'):
            for expression in re.finditer(r"(?<!`)\$\(([^)]*)\)", token):
                nested, unknown = definition_reads(expression[1], original)
                reads.extend(nested)
                unresolved.extend(unknown)
        if token == "(":
            parent = commands.pop()
            if parent:
                parent.append("$(")
            outer.append(parent)
            commands.append([])
            continue
        if token == ")" and outer:
            commands.append(outer.pop())
            continue
        if token in ";|&(){}\r\n" or (token.startswith("$") and token.endswith("=")):
            if commands[-1]:
                commands.append([])
        else:
            commands[-1].append(token)
    for position, words in enumerate(commands, 1):
        if not words:
            continue
        segment = {**original, "segment": position}
        name = words[0].strip("\"'").split("\\")[-1].casefold()
        args = tuple(words[1:])
        if name in {"get-content", "gc", "cat", "type"}:
            targets, reason = session_evidence_execution.get_content_targets(args)
            if reason or not targets:
                unresolved.append({**segment, "reason": reason or "Get-Contentの対象を静的に確定できない"})
                continue
        elif name in {"select-string", "sls"}:
            options = [arg.casefold() for arg in args]
            if "-inputobject" in options:
                continue
            targets = []
            needs_pattern = "-pattern" not in options
            for i, arg in enumerate(args):
                previous = options[i - 1] if i else ""
                if arg.startswith("-") or previous in {"-pattern", "-context", "-encoding", "-culture"}:
                    continue
                if needs_pattern and previous not in {"-path", "-literalpath"}:
                    needs_pattern = False
                else:
                    targets.append(arg)
        elif name in {"rg", "grep", "head", "tail", "more", "less", "sed", "awk", "gawk"}:
            if not session_evidence_execution.prints_file_body(name, args):
                continue
            targets = session_evidence_execution.command_file_inputs(name, args)
        elif name == "atk" and args[:1] == ("read-file",) and "--" in args:
            targets = list(args[args.index("--") + 1 :])
        else:
            continue
        static = []
        for target in targets:
            literal = target.startswith("'") and target.endswith("'")
            path = target[1:-1].replace("''", "'") if literal else target.strip('"')
            if (
                target in {"'", '"'}
                or any(char in path for char in "*?[]")
                or (not literal and (any(char in path for char in "$`") or path.startswith("@")))
            ):
                unresolved.append({**segment, "target_input": target, "reason": "読取対象に動的展開がある"})
            elif path.endswith(".subagent.md"):
                static.append(path.replace("\\", "/"))
        if static:
            reads.append({**segment, "targets": static})
    return reads, unresolved
