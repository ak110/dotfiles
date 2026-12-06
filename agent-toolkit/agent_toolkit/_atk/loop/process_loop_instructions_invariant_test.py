"""統括への委譲プロンプトとprocess-loopのスキルが指示する`atk`の操作の実在（重要経路の試験）。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import io
import itertools
import pathlib
import re
import shlex

from agent_toolkit import atk
from agent_toolkit._atk.loop import supervisor as sv

_SKILL = pathlib.Path(__file__).resolve().parents[3] / "skills" / "process-loop" / "SKILL.md"


def _commands(text: str) -> list[str]:
    return [match.strip() for match in re.findall(r"`(atk [^`]+)`", text)]


def test_commands_the_orchestrator_is_told_to_use_exist() -> None:
    """委譲プロンプトとprocess-loopのスキルが指示する`atk`のサブコマンドとオプションがCLIに実在する。  pyfltr: allow-comment"""
    commands = _commands(sv.BOOT_PROMPT) + _commands(_SKILL.read_text(encoding="utf-8"))
    assert len(commands) >= 8
    rejected = []
    for command in commands:
        words = shlex.split(re.sub(r"<[^>]+>", "PLACEHOLDER", command))[1:]
        if "--" in words:
            words = words[: words.index("--")]
        path = list(itertools.takewhile(lambda word: re.fullmatch(r"[a-z][a-z-]*", word) is not None, words))
        options = [word.split("=", 1)[0] for word in words if word.startswith("--")]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                atk._build_parser(path[0]).parse_args([*path, "--help"])  # noqa: SLF001  # pylint: disable=protected-access
            except SystemExit as error:
                if error.code not in (0, None):
                    rejected.append(command)
                    continue
        if missing := [option for option in options if option not in output.getvalue()]:
            rejected.append(f"{command}（無いオプション: {', '.join(missing)}）")
    assert not rejected, f"atkが受け付けない操作の指示: {rejected}"
