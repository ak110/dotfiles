import pathlib

import check_agent_doc_tone
import pytest


@pytest.mark.parametrize("name", ["tone-examples.md", "text-checks.md"])
def test_norm_examples_satisfy_term_contract(name: str) -> None:
    skills = pathlib.Path(__file__).resolve().parents[1] / "agent-basics/skills"
    path = skills / "writing-standards" / "references" / name
    assert not check_agent_doc_tone.term_violations(path, path.read_text(encoding="utf-8"))
