import argparse
import pathlib
import re

import pytest

from agent_toolkit._atk import review_table as table
from agent_toolkit._atk import review_table_cli
from agent_toolkit._review import review_table_format


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="atk")
    review_table_cli.build_parser(parser.add_subparsers(dest="command"))
    return parser


def test_required_labels_match_reviewee_definition_and_respond_help(capsys: pytest.CaptureFixture[str]) -> None:
    """CLIが検査する必須ラベルと、CLIの案内が名指しする定義文書のラベル一覧を一致させる。"""
    ((reference, title),) = re.findall(r"`agent-toolkit:([^`]+)`「([^」]+)」", review_table_format._LABEL_DEFINITION)  # pylint: disable=protected-access
    definition = pathlib.Path(__file__).parents[2] / "skills" / reference
    text = "\n" + definition.read_text(encoding="utf-8")
    assert f"\n# {title}\n" in text
    section = text.split("\n## 応答のラベル\n", 1)[1].split("\n## ", 1)[0]
    defined = re.findall(r"^- `([^`]+:)`", section, flags=re.MULTILINE)
    labels = [*table.RESPONSE_LABELS, *table.NO_RESPONSE_REASON_LABELS]
    assert defined == [*table.RESPONSE_LABELS, review_table_format.CAUSE_AXES_LABEL, *table.NO_RESPONSE_REASON_LABELS]

    with pytest.raises(SystemExit) as exc_info:
        _parser().parse_args(["review-table", "respond", "--help"])

    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert all(f"`{label}`" in help_text for label in labels)
    assert review_table_format._LABEL_DEFINITION in help_text  # pylint: disable=protected-access
