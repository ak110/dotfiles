import pathlib
import re

from agent_toolkit._common import prevention_kinds
from agent_toolkit._plan.structure import constants

_BUGFIX = pathlib.Path(__file__).resolve().parents[4] / "agent-basics" / "skills" / "bugfix"


def _documented_required_lines() -> list[tuple[str, str]]:
    text = (_BUGFIX / "SKILL.md").read_text(encoding="utf-8")
    section = text.split("\n## 記録\n", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"^- (\S+?): <(.+)>$", section, re.MULTILINE)


def _documented_optional_lines() -> list[tuple[str, str]]:
    text = (_BUGFIX / "SKILL.md").read_text(encoding="utf-8")
    return re.findall(r"^- (\S+?): <(.+)>（.+任意）$", text, re.MULTILINE) + re.findall(
        r"^`(\S+?):`の行には、(.+)を書く。$", text, re.MULTILINE
    )


def test_record_labels_match_bugfix_documents() -> None:
    assert list(constants.CAUSE_RECORD_REQUIRED_LABELS.items()) == _documented_required_lines()
    assert list(constants.CAUSE_RECORD_OPTIONAL_LABELS.items()) == _documented_optional_lines()


def test_prevention_kinds_match_prevention_document() -> None:
    text = (_BUGFIX / "references" / "prevention-and-ci.md").read_text(encoding="utf-8")
    section = text.split("\n### `再発防止:`の行\n", 1)[1].split("\n## ", 1)[0]
    line = next(line for line in section.splitlines() if line.startswith("- 採らない場合は"))
    assert re.findall(r"`([^`]+)`", line) == [*prevention_kinds.NOT_ADOPTED_KINDS, "引き継ぎ"]
    assert re.findall(r"^`再発防止: (.+)`$", section, re.MULTILINE) == [
        _adopted_form(constants.CAUSE_RECORD_REQUIRED_LABELS["再発防止"])
    ]


def _adopted_form(text: str) -> str:
    return text.split("`", 2)[1]


def test_investigation_output_uses_bugfix_record() -> None:
    path = pathlib.Path(__file__).resolve().parents[3] / "skills/delegate/roles/defect-investigation.subagent.md"
    output = path.read_text(encoding="utf-8").split("\n## 出力\n", 1)[1].split("```text\n", 1)[1].split("```", 1)[0]
    [(source, heading)] = re.findall(r"`agent-basics:([^`]+)`「([^」]+)」", output)
    document = _BUGFIX.parent / source
    assert document == _BUGFIX / "SKILL.md"
    section = document.read_text(encoding="utf-8").split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    assert re.findall(r"^- (\S+?): <(.+)>$", section, re.MULTILINE) == list(constants.CAUSE_RECORD_REQUIRED_LABELS.items())
    assert not any(f"{label}:" in output for label in constants.CAUSE_RECORD_REQUIRED_LABELS)
