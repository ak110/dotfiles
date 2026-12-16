"""シェルスクリプトでpipefailと後段の早期終了が重なる候補を観測して警告する。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import sys

from agent_toolkit._common.shell_segments import extract_execution_pipelines
from agent_toolkit._common.shell_tokens import strip_redirections


def _early_reader(tokens: tuple[str, ...]) -> str | None:
    if not tokens:
        return None
    name = pathlib.PurePosixPath(tokens[0]).name
    if name == "head":
        return name
    if name != "grep":
        return None
    args = iter(tokens[1:])
    for token in args:
        if token == "--":
            break
        if token in {"--quiet", "--silent", "--max-count"} or token.startswith("--max-count="):
            return name
        if token in {"--regexp", "--file", "--after-context", "--before-context", "--context", "--devices", "--directories"}:
            next(args, None)
        elif token.startswith("-") and not token.startswith("--"):
            letters = token[1:]
            for index, letter in enumerate(letters):
                if letter in "qm":
                    return name
                if letter in "efABCDd":
                    if index == len(letters) - 1:
                        next(args, None)
                    break
    return None


def _pipefail_candidate(source: str) -> str | None:
    if "pipefail" not in source:
        return None
    enabled = False
    for pipeline in extract_execution_pipelines(source, expand_shell=False):
        segments = [strip_redirections(part.tokens) for part in pipeline]
        if len(segments) == 1:
            tokens = segments[0]
            if len(tokens) == 3 and tokens[0] == "set" and tokens[1].endswith("o") and tokens[2] == "pipefail":
                enabled = tokens[1].startswith("-")
        elif enabled:
            for tokens in segments[1:]:
                if reader := _early_reader(tokens):
                    return reader
    return None


def observe(files: list[str]) -> None:
    root = pathlib.Path.cwd().resolve()
    for name in files:
        if not name.endswith((".sh", ".bash", ".sh.tmpl")):
            continue
        try:
            path = (root / name).resolve()
            if not path.is_relative_to(root):
                continue
            reader = _pipefail_candidate(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError:
            continue
        if reader is not None:
            print(
                f"{name}: pipefailと後段{reader}の早期終了が重なる候補。"
                "前段の結果を確認し、必要なら全入力を読むか生成と検索を分ける。",
                file=sys.stderr,
            )
