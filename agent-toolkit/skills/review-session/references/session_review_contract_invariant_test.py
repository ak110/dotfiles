import pathlib

import pytest
from agent_toolkit._testing import cli_examples


def test_receiver_required_input_mutation_is_detected(tmp_path: pathlib.Path) -> None:
    parser = cli_examples.registered_parser("session-review-prepare")
    document = tmp_path / "guide.md"
    document.write_text(
        "```text\natk run-script session-review-prepare -- --transcript /absolute/t.jsonl --target-repo /absolute/repo\n```\n",
        encoding="utf-8",
    )
    assert cli_examples.validate_document(document, parsers={"session-review-prepare": parser}) == 1
    parser.add_argument("--required-contract-input", required=True)
    with pytest.raises(AssertionError, match="required-contract-input"):
        cli_examples.validate_document(document, parsers={"session-review-prepare": parser})
