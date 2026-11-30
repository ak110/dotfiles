import pytest

from agent_toolkit._plan import structure

pytestmark = pytest.mark.windows

# 判定は配置の型だけを見るため、実在しない架空のスキルで型ごとに確かめる。
_BASICS = "agent-basics"


@pytest.mark.parametrize(
    "path",
    [
        f"{_BASICS}/skills/example/SKILL.md",
        f"{_BASICS}/skills/example/references/guide.md",
    ],
)
def test_quality_documents_are_agent_doc_targets(path: str) -> None:
    assert structure.is_agent_doc_target_file(path)


def test_plugin_readme_keeps_human_document_scope() -> None:
    assert not structure.is_agent_doc_target_file("agent-basics/README.md")
