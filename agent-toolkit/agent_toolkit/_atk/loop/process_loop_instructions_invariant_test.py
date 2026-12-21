"""オーケストレーターへの委譲プロンプトとprocess-loop系のスキルが指示する`atk`の操作の実在。  pyfltr: allow-comment

重要経路の試験である。
"""

from __future__ import annotations

import contextlib
import io
import itertools
import pathlib
import re
import shlex

from agent_toolkit import atk
from agent_toolkit._atk.loop import periodic_notices, supervisor_inbox, supervisor_lines
from agent_toolkit._atk.loop import supervisor as sv

_SKILLS = [
    *sorted((pathlib.Path(__file__).resolve().parents[3] / "skills" / "process-loop").rglob("*.md")),
    pathlib.Path(__file__).resolve().parents[3] / "skills" / "delegate" / "roles" / "process-loop-audit.subagent.md",
]


def _commands(text: str) -> list[list[str]]:
    """本文の`atk ...`を引数の列にする。`exec -- <atkの引数>`は後ろの操作も別のコマンドとして返す。  pyfltr: allow-comment"""
    commands = []
    for match in re.findall(r"`(atk [^`]+)`", text):
        words = shlex.split(re.sub(r"<[^>]+>", "PLACEHOLDER", match.strip()))[1:]
        if "--" in words:
            prefix = words[: words.index("--")]
            commands.append(prefix)
            words = words[words.index("--") + 1 :]
            if prefix[:3] != ["wi", "process-loop", "exec"] or not words or words[0] == "PLACEHOLDER":
                continue
        commands.append(words)
    return commands


def _rejection(words: list[str]) -> str | None:
    path = list(itertools.takewhile(lambda word: re.fullmatch(r"[a-z][a-z-]*", word) is not None, words))
    options = [word.split("=", 1)[0] for word in words if word.startswith("--")]
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        try:
            atk._build_parser(path[0]).parse_args([*path, "--help"])  # noqa: SLF001
        except SystemExit as error:
            if error.code not in (0, None):
                return "atk " + " ".join(words)
    if missing := [option for option in options if option not in output.getvalue()]:
        return f"atk {' '.join(words)}（無いオプション: {', '.join(missing)}）"
    return None


def test_commands_the_orchestrator_is_told_to_use_exist() -> None:
    """委譲プロンプトとprocess-loopのスキルが指示する`atk`のサブコマンドとオプションがCLIに実在する。  pyfltr: allow-comment"""
    commands = _commands(sv.BOOT_PROMPT) + [
        words for skill in _SKILLS for words in _commands(skill.read_text(encoding="utf-8"))
    ]
    assert len(commands) >= 8
    rejected = [problem for words in commands if (problem := _rejection(words)) is not None]
    assert not rejected, f"atkが受け付けない操作の指示: {rejected}"


def test_queue_notification_routes_the_default_and_exceptions_to_selection() -> None:
    line = supervisor_lines.item_line({"id": "periodic-queue-1", "periodic": "queue", "body": None})
    assert "atk wi process-loop candidates --pullで" in line
    assert "process-wi/references/selection.md「レーン分けと配分」に従い同じturnで割り当てを決める" in line
    assert "割り当てる" not in line
    assert "periodic-done" not in line, "実施はスーパーバイザーが記録する"


def test_phase_headings_match_the_lane_role() -> None:
    """レーン担当が相の報告の後に返す見出しと、報告済みの終了の判定が使う見出しが一致する。  pyfltr: allow-comment"""
    role = pathlib.Path(__file__).resolve().parents[3] / "skills" / "delegate" / "roles" / "exec.subagent.md"
    line = next(line for line in role.read_text(encoding="utf-8").splitlines() if "相の見出し（" in line)
    assert set(re.findall(r"`([^`]+完了)`", line)) == supervisor_inbox.PHASE_HEADINGS


def test_audit_role_atk_examples_have_no_pipe_or_redirect() -> None:
    role = pathlib.Path(__file__).resolve().parents[3] / "skills" / "delegate" / "roles" / "process-loop-audit.subagent.md"
    examples = [re.sub(r"<[^>]+>", "PLACEHOLDER", match) for match in re.findall(r"`(atk [^`]+)`", role.read_text("utf-8"))]
    assert len(examples) >= 8
    assert not [item for item in examples if any(token in item for token in ("|", "2>&1", ">"))]


def test_periodic_notice_references_resolve() -> None:
    skills = pathlib.Path(__file__).resolve().parents[3] / "skills"
    for key, (_, action) in periodic_notices.NOTICES.items():
        for target, heading in re.findall(r"([a-z][a-z0-9./_-]+)(?:の)?「([^」]+)」", action):
            path = skills / target if target.endswith(".md") else skills / target / "SKILL.md"
            assert path.is_file(), (key, path)
            headings = re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
            assert heading in headings, (key, path, heading)
