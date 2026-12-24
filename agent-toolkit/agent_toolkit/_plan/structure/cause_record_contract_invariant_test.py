import pathlib
import re

from agent_toolkit._common import prevention_kinds
from agent_toolkit._plan.structure import constants

_BUGFIX = pathlib.Path(__file__).resolve().parents[4] / "agent-basics" / "skills" / "bugfix"


def _documented_required_lines() -> list[tuple[str, str]]:
    """`SKILL.md`「記録」の箇条`- <行頭語>: <書く内容>`を順に読む。"""
    text = (_BUGFIX / "SKILL.md").read_text(encoding="utf-8")
    section = text.split("\n## 記録\n", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"^- (\S+?): <(.+)>$", section, re.MULTILINE)


def _documented_optional_lines() -> list[tuple[str, str]]:
    text = (_BUGFIX / "SKILL.md").read_text(encoding="utf-8")
    return re.findall(r"^`(\S+?):`の行には、(.+)を書く。$", text, re.MULTILINE)


def test_record_labels_match_bugfix_documents() -> None:
    """検査が使う行頭語・順序・書く内容は、定義元の文書の文言と一致する。片側だけの改訂はここで失敗する。"""
    assert list(constants.CAUSE_RECORD_REQUIRED_LABELS.items()) == _documented_required_lines()
    assert list(constants.CAUSE_RECORD_OPTIONAL_LABELS.items()) == _documented_optional_lines()


def test_prevention_kinds_match_prevention_document() -> None:
    """`再発防止:`の行の種類の語は、定義元の`SKILL.md`「`再発防止:`の行」の語と一致する。  pyfltr: allow-comment"""
    text = (_BUGFIX / "references" / "prevention-and-ci.md").read_text(encoding="utf-8")
    section = text.split("\n### `再発防止:`の行\n", 1)[1].split("\n## ", 1)[0]
    items = [line.split("（", 1)[0] for line in section.splitlines() if line.startswith("- ")]
    kinds = [*prevention_kinds.ADOPTED_KINDS, *prevention_kinds.NOT_ADOPTED_KINDS, "引き継ぎ"]
    assert [kind for item in items for kind in re.findall(r"`([^`]+)`", item)] == kinds


def _listed_kinds(line: str, lead: str, tail: str) -> list[str]:
    return re.findall(r"`([^`]+)`", line.split(lead, 1)[1].split(tail, 1)[0])


def test_investigation_samples_list_prevention_kinds() -> None:
    """調査の見本の`再発防止:`の行は、行頭に置く語を検査が受け付ける語と同じ順で示す。  pyfltr: allow-comment

    見本だけを見て書く担当が語を知らずに書き、`atk wi add`の警告で書き直す往復を防ぐ。
    """
    root = pathlib.Path(__file__).resolve().parents[3] / "skills" / "delegate"
    for path in (root / "roles" / "defect-investigation.parent.md", root / "roles" / "defect-investigation.subagent.md"):
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("再発防止: <")]
        assert len(lines) == 1, path
        assert _listed_kinds(lines[0], "採る策は", "のどれかの語") == list(prevention_kinds.ADOPTED_KINDS), path
        assert _listed_kinds(lines[0], "採らない場合は", "のどれかの区分名") == list(prevention_kinds.NOT_ADOPTED_KINDS), path
