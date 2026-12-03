"""Codex投影へ同期する原本の配置が生成同期の対象に含まれることを確かめる。"""

import pathlib
import tomllib

from pytools._internal import codex_plugin_manifests
from scripts.verification_scan_rules import scan_files

# Codex plugin manifest生成器が入力にするのは、skills直下とスキルの2階層目までのファイルである。
_SKILLS_DEPTHS = frozenset({3, 4, 5})


def test_tracked_plugin_manifests_match_generator() -> None:
    root = pathlib.Path(__file__).resolve().parent
    diagnostics = codex_plugin_manifests.check_diagnostics(root, include_codex_root=False)
    assert not diagnostics, (
        "\n".join(diagnostics) + "\nuv run --frozen python scripts/sync_codex_plugin_manifests.py で同期してください。"
    )


def test_sync_targets_cover_agent_toolkit_skills() -> None:
    """skillsの実在する全ファイル（2階層目まで）と、Codex向け`AGENTS.md`の生成元を生成同期の起動対象に含める。"""
    root = pathlib.Path(__file__).resolve().parent
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    targets = config["tool"]["pyfltr"]["custom-commands"]["sync-generated-files"]["targets"]
    tracked = [path.relative_to(root) for path in scan_files(__file__)]
    skills = [path for path in tracked if len(path.parts) in _SKILLS_DEPTHS]
    assert skills
    others = (
        pathlib.Path(".chezmoi-source/dot_claude/rules/myprojects-common.md"),
        pathlib.Path("agent-toolkit/delegation_contract_invariant_test.py"),
        pathlib.Path("agent-toolkit/task_documents_invariant_test.py"),
        pathlib.Path("agent-toolkit/hooks/rules_context_registration_invariant_test.py"),
    )

    uncovered = [path.as_posix() for path in (*skills, *others) if not any(path.match(pattern) for pattern in targets)]
    assert not uncovered, "\n".join(uncovered)
