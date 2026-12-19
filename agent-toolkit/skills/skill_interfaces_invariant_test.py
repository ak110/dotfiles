import re
from pathlib import Path

import yaml

_SKILLS = Path(__file__).resolve().parent
_REPO_ROOT = _SKILLS.parents[1]

_PUBLIC_SKILLS: dict[Path, frozenset[str]] = {
    _REPO_ROOT / "agent-basics" / "skills": frozenset(
        {
            "harden-from-history",
            "improve-agent-readiness",
            "lock-golden-paths",
            "video-production",
        }
    ),
    _SKILLS: frozenset(
        {
            "add-awi-by-user",
            "atk-mode",
            "continue",
            "export-session",
            "implement",
            "intervene",
            "process-loop",
            "process-user-comments",
            "process-wi",
            "review-session",
        }
    ),
    _REPO_ROOT / ".chezmoi-source" / "dot_claude" / "skills": frozenset(
        {
            "apply-followup-ledger",
        }
    ),
    _REPO_ROOT / ".claude" / "skills": frozenset(),
}


def _read_frontmatter(skill_md: Path) -> dict[str, object]:
    matched = re.match(r"---\n(.*?)\n---\n", skill_md.read_text(encoding="utf-8"), re.DOTALL)
    assert matched is not None, f"frontmatterを読めない: {skill_md}"
    loaded = yaml.safe_load(matched[1])
    assert isinstance(loaded, dict), f"frontmatterがマッピングでない: {skill_md}"
    return loaded


def test_openai_interface_display_name_matches_skill_directory() -> None:
    for manifest in sorted(_SKILLS.glob("*/agents/openai.yaml")):
        data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        assert data["interface"]["display_name"] == manifest.parents[1].name, (
            f"Codexの入力補助はinterface.display_nameを候補名として表示するため、スキルのディレクトリ名と一致させる: {manifest}"
        )


def test_user_only_skills_disallow_implicit_invocation_in_codex() -> None:
    user_only = []
    for skill in sorted(_SKILLS.glob("*/SKILL.md")):
        if _read_frontmatter(skill).get("disable-model-invocation") is True:
            user_only.append(skill.parent)
    assert user_only, "ユーザー起動専用のスキルが見つからず、検査が空回りしている"
    for directory in user_only:
        manifest = directory / "agents" / "openai.yaml"
        assert manifest.is_file(), f"Codexでの暗黙の起動を禁じるため、{manifest}を置く"
        policy = yaml.safe_load(manifest.read_text(encoding="utf-8")).get("policy") or {}
        assert policy.get("allow_implicit_invocation") is False, (
            f"disable-model-invocationのスキルはCodexでもallow_implicit_invocationをfalseにする: {manifest}"
        )


def test_internal_skills_are_not_user_invocable() -> None:
    for skills_dir, public_names in _PUBLIC_SKILLS.items():
        skill_files = sorted(skills_dir.glob("*/SKILL.md"))
        assert skill_files, f"スキルが見つからない: {skills_dir}"
        actual_names = {s.parent.name for s in skill_files}
        unknown_public = public_names - actual_names
        assert not unknown_public, f"実在しない公開スキルが登録されている ({skills_dir}): {sorted(unknown_public)}"
        for skill in skill_files:
            fm = _read_frontmatter(skill)
            name = skill.parent.name
            if name in public_names:
                assert fm.get("user-invocable") is not False, f"公開スキルにuser-invocable: falseが付いている: {skill}"
            else:
                assert fm.get("user-invocable") is False, (
                    f"内部スキルはスラッシュコマンド一覧の肥大化を防ぐためuser-invocable: falseを付ける: {skill}"
                )
