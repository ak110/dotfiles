from __future__ import annotations

import contextlib
import io
import itertools
import pathlib
import re
import shlex

import yaml

from agent_toolkit import atk
from agent_toolkit._atk.loop import periodic_notices, supervisor_lines
from agent_toolkit._atk.loop import supervisor as sv

_ROOT = pathlib.Path(__file__).resolve().parents[3] / "skills"
_AUDIT = _ROOT / "delegate" / "roles" / "process-loop-audit.subagent.md"
_SKILLS = [*sorted((_ROOT / "process-loop").rglob("*.md")), _AUDIT]


def _commands(text: str) -> list[list[str]]:
    commands = []
    for match in re.findall(r"`(atk [^`]+)`", text):
        words = shlex.split(re.sub(r"<[^>]+>", "PLACEHOLDER", match.strip()))[1:]
        if "--" in words:
            words = words[: words.index("--")]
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
    # 説明文はほかの操作のオプションにも触れるため、使い方の行だけで確かめる。 pyfltr: allow-comment(判断の理由)
    accepted = re.findall(r"--[a-z][a-z-]*", output.getvalue().partition("\n\n")[0])
    if missing := [option for option in options if option not in accepted]:
        return f"atk {' '.join(words)}（無いオプション: {', '.join(missing)}）"
    return None


def test_commands_the_orchestrator_is_told_to_use_exist() -> None:
    commands = _commands(sv.BOOT_PROMPT) + [
        words for skill in _SKILLS for words in _commands(skill.read_text(encoding="utf-8"))
    ]
    assert len(commands) >= 8
    rejected = [problem for words in commands if (problem := _rejection(words)) is not None]
    assert not rejected, f"atkが受け付けない操作の指示: {rejected}"


def test_launch_commands_give_every_required_input_of_the_role() -> None:
    commands = [
        words for words in _commands(_SKILLS[0].read_text(encoding="utf-8")) if words[:3] == ["agents", "start", "--role"]
    ]
    roles = {words[3]: words for words in commands if words[3] != "PLACEHOLDER"}
    assert set(roles) == {"exec", "publication", "add-wi", "improvement-survey"}
    for role, words in roles.items():
        given = dict(word.split("=", 1) for option, word in itertools.pairwise(words) if option == "--param")
        front = yaml.safe_load((_ROOT / "delegate" / "roles" / f"{role}.subagent.md").read_text("utf-8").split("---\n")[1])
        required = set(front["required_inputs"])
        for rule in front.get("required_inputs_when", []):
            if rule["when"].items() <= given.items():
                required |= set(rule["inputs"])
        assert required - {"引き継ぎ記録先"} <= given.keys(), role
        assert given.keys() <= required | set(front.get("optional_inputs", [])), role


def test_queue_notification_routes_the_default_and_exceptions_to_selection() -> None:
    line = supervisor_lines.item_line({"id": "periodic-queue-1", "periodic": "queue", "body": None})
    assert "atk wi process-loop candidates --pullで" in line
    assert "「次の割り当て」のコマンドをprocess-wi/references/selection.md「選定」に従って実行する" in line
    assert "割り当てる" not in line
    assert "periodic-done" not in line, "実施はスーパーバイザーが記録する"


def test_audit_role_atk_examples_have_no_pipe_or_redirect() -> None:
    examples = [re.sub(r"<[^>]+>", "PLACEHOLDER", match) for match in re.findall(r"`(atk [^`]+)`", _AUDIT.read_text("utf-8"))]
    assert "atk lane delete --list --summary" in examples
    assert not [item for item in examples if any(token in item for token in ("|", "2>&1", ">"))]


def test_periodic_notice_references_resolve() -> None:
    skills = pathlib.Path(__file__).resolve().parents[3] / "skills"
    for key, (_, action) in periodic_notices.NOTICES.items():
        for target, heading in re.findall(r"([a-z][a-z0-9./_-]+)(?:の)?「([^」]+)」", action):
            path = skills / target if target.endswith(".md") else skills / target / "SKILL.md"
            assert path.is_file(), (key, path)
            headings = re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
            assert heading in headings, (key, path, heading)
