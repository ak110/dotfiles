import argparse
import pathlib
import re

import pytest

from agent_toolkit._atk import review_table_cli
from agent_toolkit._review import review_table_format

_LABEL_DEFINITION = "`agent-toolkit:exec-review/references/review-record-response.md`「指摘への応答と採否の書式」"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="atk")
    review_table_cli.build_parser(parser.add_subparsers(dest="command"))
    return parser


def test_standard_labels_match_reviewee_definition_and_respond_help(capsys: pytest.CaptureFixture[str]) -> None:
    ((reference, title),) = re.findall(r"`agent-toolkit:([^`]+)`「([^」]+)」", _LABEL_DEFINITION)
    definition = pathlib.Path(__file__).parents[2] / "skills" / reference
    text = "\n" + definition.read_text(encoding="utf-8")
    assert f"\n# {title}\n" in text
    section = text.split("\n## 応答のラベル\n", 1)[1].split("\n## ", 1)[0]
    defined = re.findall(r"^- `([^`]+:)`", section, flags=re.MULTILINE)
    labels = [*review_table_format.RESPONSE_LABELS, *review_table_format.NO_RESPONSE_REASON_LABELS]
    assert defined == [
        *review_table_format.RESPONSE_LABELS,
        review_table_format.CAUSE_AXES_LABEL,
        *review_table_format.NO_RESPONSE_REASON_LABELS,
    ]

    with pytest.raises(SystemExit) as exc_info:
        _parser().parse_args(["review-table", "respond", "--help"])

    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert all(f"`{label}`" in help_text for label in labels)
    assert _LABEL_DEFINITION in help_text
    assert all(f"`{value}`" in help_text for value in review_table_format.DISPOSITION_VALUES)


def test_decision_labels_match_reviewee_definition_and_respond_help(capsys: pytest.CaptureFixture[str]) -> None:
    """採否の標準ラベルを、定義文書の「採否のラベル」と`respond --help`が全て示す。  pyfltr: allow-comment"""
    ((reference, _title),) = re.findall(r"`agent-toolkit:([^`]+)`「([^」]+)」", _LABEL_DEFINITION)
    text = (pathlib.Path(__file__).parents[2] / "skills" / reference).read_text(encoding="utf-8")
    section = text.split("\n## 採否のラベル\n", 1)[1].split("\n## ", 1)[0]
    defined = re.findall(r"^- `([^`]+:)`", section, flags=re.MULTILINE)
    assert defined == [*review_table_format.DECISION_LABELS, *review_table_format.METHOD_REVIEW_LABELS]

    with pytest.raises(SystemExit):
        _parser().parse_args(["review-table", "respond", "--help"])
    help_text = capsys.readouterr().out
    labels = (*review_table_format.DECISION_LABELS, *review_table_format.METHOD_REVIEW_LABELS)
    assert all(f"`{label}`" in help_text for label in labels)
