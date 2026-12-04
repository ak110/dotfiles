from pathlib import Path

from agent_toolkit._testing.git_repository import commit_all, init_repository

from scripts.verification_scan_rules import scan_files

_ROOT = Path(__file__).resolve().parents[1]
_TOOLKIT = "agent-toolkit/agent_toolkit"
_HOOKS = f"{_TOOLKIT}/_hooks"
_SKILLS = "agent-toolkit/skills"


def test_shared_enumeration_reads_the_declared_files(tmp_path: Path) -> None:
    hook_paths = {name: "" for name in (f"{_HOOKS}/in.py", f"{_HOOKS}/sub/in.py", f"{_HOOKS}/sub/in_test.py")}
    repository = init_repository(
        tmp_path / "repo",
        files={
            **hook_paths,
            f"{_SKILLS}/tracked.md": "",
            f"{_SKILLS}/removed.md": "",
            f"{_SKILLS}/declared-delivery-1.md": "",
            f"{_SKILLS}/not-delivery-1a.md": "",
            "scripts/external.py": "",
            "docs/example.md": "",
        },
    )
    commit_all(repository, "追跡する走査対象")
    (repository / _SKILLS / "removed.md").unlink()
    (repository / _SKILLS / "untracked.md").write_text("", encoding="utf-8")
    (repository / f"{_HOOKS}/untracked.py").write_text("", encoding="utf-8")

    def files(test: str, kind: str = "source") -> set[str]:
        return {path.relative_to(repository).as_posix() for path in scan_files(str(_ROOT / test), kind, repository=repository)}

    assert files(f"{_HOOKS}/message_language_invariant_test.py") == {
        f"{_HOOKS}/in.py",
        f"{_HOOKS}/sub/in.py",
        f"{_HOOKS}/untracked.py",
    }
    assert files("agent-toolkit/comment_file_reference_invariant_test.py", "names") == {*hook_paths, "scripts/external.py"}
    assert files("agent_basics_standalone_invariant_test.py") == {
        f"{_SKILLS}/tracked.md",
        f"{_SKILLS}/untracked.md",
        f"{_SKILLS}/declared-delivery-1.md",
        f"{_SKILLS}/not-delivery-1a.md",
    }
    assert files("agent_basics_standalone_invariant_test.py", "names") == {f"{_SKILLS}/declared-delivery-1.md"}
    assert files("markdown_link_anchor_invariant_test.py") == {
        "docs/example.md",
        f"{_SKILLS}/tracked.md",
        f"{_SKILLS}/declared-delivery-1.md",
        f"{_SKILLS}/not-delivery-1a.md",
    }
