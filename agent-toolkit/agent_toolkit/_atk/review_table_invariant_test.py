import argparse
import pathlib
import re

import pytest

from agent_toolkit._atk import review_table_cli
from agent_toolkit._review import review_table_format

_LABEL_DEFINITION = "`agent-toolkit:exec-review/references/fix.md`「採否と応答の記録」"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="atk")
    review_table_cli.build_parser(parser.add_subparsers(dest="command"))
    return parser


def test_standard_labels_match_reviewee_definition_and_respond_help(capsys: pytest.CaptureFixture[str]) -> None:
    ((reference, title),) = re.findall(r"`agent-toolkit:([^`]+)`「([^」]+)」", _LABEL_DEFINITION)
    definition = pathlib.Path(__file__).parents[2] / "skills" / reference
    section = definition.read_text(encoding="utf-8").split(f"\n### {title}\n", 1)[1].split("\n### ", 1)[0]
    labels = [
        review_table_format.DISPOSITION_LABEL,
        *review_table_format.RESPONSE_LABELS,
        *review_table_format.NO_RESPONSE_REASON_LABELS,
    ]
    with pytest.raises(SystemExit) as exc_info:
        _parser().parse_args(["review-table", "respond", "--help"])

    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert all(f"`{label}" in section and f"`{label}`" in help_text for label in labels)
    assert _LABEL_DEFINITION in help_text
    assert all(f"`{value}`" in help_text for value in review_table_format.DISPOSITION_VALUES)
