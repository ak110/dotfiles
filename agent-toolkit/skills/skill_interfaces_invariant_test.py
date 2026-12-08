import re
from pathlib import Path

import yaml

_SKILLS = Path(__file__).resolve().parent


def test_openai_interface_display_name_matches_skill_directory() -> None:
    for manifest in sorted(_SKILLS.glob("*/agents/openai.yaml")):
        data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        assert data["interface"]["display_name"] == manifest.parents[1].name, (
            f"Codexの入力補助はinterface.display_nameを候補名として表示するため、スキルのディレクトリ名と一致させる: {manifest}"
        )


def test_user_only_skills_disallow_implicit_invocation_in_codex() -> None:
    user_only = []
    for skill in sorted(_SKILLS.glob("*/SKILL.md")):
        matched = re.match(r"---\n(.*?)\n---\n", skill.read_text(encoding="utf-8"), re.DOTALL)
        assert matched is not None, f"frontmatterを読めない: {skill}"
        if yaml.safe_load(matched[1]).get("disable-model-invocation") is True:
            user_only.append(skill.parent)
    assert user_only, "ユーザー起動専用のスキルが見つからず、検査が空回りしている"
    for directory in user_only:
        manifest = directory / "agents" / "openai.yaml"
        assert manifest.is_file(), f"Codexでの暗黙の起動を禁じるため、{manifest}を置く"
        policy = yaml.safe_load(manifest.read_text(encoding="utf-8")).get("policy") or {}
        assert policy.get("allow_implicit_invocation") is False, (
            f"disable-model-invocationのスキルはCodexでもallow_implicit_invocationをfalseにする: {manifest}"
        )
