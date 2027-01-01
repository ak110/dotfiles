import os
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

from agent_toolkit._common import task_documents
from agent_toolkit._git import command as git_command

from pytools._internal.common import find_dotfiles_root

_TOOLKIT = "agent-toolkit/agent_toolkit"
_HOOKS = f"{_TOOLKIT}/_hooks"
_ROLES = f"agent-toolkit/{task_documents.ROLE_DOCUMENT_DIRECTORY}"
_DOC_ROOTS = ("agent-basics", "agent-toolkit", ".claude/skills")
ScanMode = Literal["tree", "tracked", "tracked-and-untracked"]


@dataclass(frozen=True)
class Scan:
    roots: tuple[str, ...] = ("",)
    names: tuple[str, ...] = ("*",)
    excluded_names: tuple[str, ...] = ()
    excluded_directories: tuple[str, ...] = ()
    recursive: bool = True
    mode: ScanMode = "tree"
    name_regex: str = ""

    def matches(self, path: str) -> bool:
        parent, _, name = path.rpartition("/")
        if not any(parent == root or (self.recursive and (not root or parent.startswith(root + "/"))) for root in self.roots):
            return False
        if self.excluded_directories and any(part in self.excluded_directories for part in parent.split("/")):
            return False
        return (
            (not self.name_regex or re.fullmatch(self.name_regex, name) is not None)
            and any(fnmatchcase(name, pattern) for pattern in self.names)
            and not any(fnmatchcase(name, pattern) for pattern in self.excluded_names)
        )

    def files(self, repository: Path) -> list[Path]:
        if self.mode == "tree":
            candidates = (
                path
                for root in self.roots
                for name in self.names
                for path in (repository / root).glob(("**/" if self.recursive else "") + name)
            )
        else:
            args = ["ls-files", "-z"]
            if self.mode == "tracked-and-untracked":
                args.extend(("--cached", "--others", "--exclude-standard"))
            pathspecs = [
                ":(glob)" + (root + "/" if root else "") + ("**/" if self.recursive else "") + name
                for root in self.roots
                for name in self.names
            ]
            listed = git_command.run(
                [*args, "--", *pathspecs],
                repository,
                env=os.environ,
                capture_output=True,
                check=True,
                recover_stale_lock=False,
            ).stdout
            candidates = (repository / os.fsdecode(name) for name in listed.split(b"\0") if name)
        return sorted({path for path in candidates if self.matches(path.relative_to(repository).as_posix()) and path.is_file()})


def _python(*roots: str, excluded_directories: tuple[str, ...] = ()) -> Scan:
    return Scan(roots, ("*.py",), ("*_test.py",), excluded_directories)


SCANS: dict[str, dict[str, Scan]] = {
    f"{_TOOLKIT}/_atk/wi/frontmatter_key_inventory_invariant_test.py": {
        "source": _python(f"{_TOOLKIT}/_atk"),
        "approvals": Scan((f"{_TOOLKIT}/_common",), ("operation_approvals.py",), recursive=False),
    },
    f"{_HOOKS}/block_hooks_invariant_test.py": {
        "source": _python(_TOOLKIT),
        "pretooluse": Scan((f"{_HOOKS}/pretooluse",), ("*.py",), ("*_test.py",), recursive=False),
    },
    f"{_HOOKS}/codex_record_copy_invariant_test.py": {"source": _python(_HOOKS)},
    f"{_HOOKS}/message_language_invariant_test.py": {"source": _python(_HOOKS)},
    f"{_HOOKS}/output_contract_invariant_test.py": {
        "source": _python(_HOOKS),
        "entry": Scan((_TOOLKIT,), ("hook.py",), recursive=False),
    },
    f"{_HOOKS}/warning_escape_wording_invariant_test.py": {
        "source": Scan(
            (_HOOKS, f"{_TOOLKIT}/_agents_server", "agent-toolkit/hooks"),
            ("*.py", "*.ts", "*.tsx"),
            ("*_test.py", "*.test.ts", "*.test.tsx"),
        ),
    },
    f"{_TOOLKIT}/warning_actionability_invariant_test.py": {
        "source": _python(_TOOLKIT, "pytools", excluded_directories=("_testing",)),
    },
    "agent-toolkit/comment_file_reference_invariant_test.py": {
        "source": Scan(("agent-toolkit",), ("*.py",), mode="tracked"),
        "names": Scan(names=("*.py",), mode="tracked"),
    },
    "agent-toolkit/delegation_contract_invariant_test.py": {
        "launch-contracts": Scan(("agent-toolkit/skills",), ("*.md",)),
        "parents": Scan((_ROLES,), ("*.parent.md",), recursive=False),
        "recipients": Scan((_ROLES,), ("*.subagent.md",), recursive=False),
    },
    "agent-toolkit/hooks/plugin_launch_invariant_test.py": {
        "source": _python(_TOOLKIT),
        "hooks": Scan(("agent-toolkit/hooks",), ("*.ts", "*.tsx", "*.json"), ("*.test.ts", "*.test.tsx"), recursive=False),
        "scripts": Scan(("agent-toolkit/scripts",), recursive=False),
        "editing-skill": Scan((".claude/skills/agent-toolkit-edit",), ("*.md",)),
    },
    f"{_TOOLKIT}/wait_ci_invariant_test.py": {"source": Scan(("agent-toolkit/skills",), ("*.md",))},
    "agent-toolkit/display_time_invariant_test.py": {
        "source": Scan(
            ("agent-toolkit", "pytools", "scripts"),
            ("*.py", "*.ts", "*.tsx", "*.js"),
            ("*_test.py", "test_*.py", "conftest.py", "*.test.ts", "*.test.tsx"),
            ("_testing", "tests", "node_modules"),
            mode="tracked-and-untracked",
        ),
    },
    "agent-toolkit/file_time_comparison_invariant_test.py": {
        "source": Scan(("",), ("*.py",), ("*_test.py", "test_*.py", "conftest.py"), ("_testing", "tests"), mode="tracked"),
    },
    "agent-toolkit/import_cycle_invariant_test.py": {"source": Scan((_TOOLKIT,), ("*.py",), ("*_test.py", "conftest.py"))},
    "agent-toolkit/json_lines_invariant_test.py": {
        "source": Scan(("",), ("*.py",), ("*_test.py", "test_*.py", "conftest.py"), ("_testing", "tests"), mode="tracked"),
    },
    "agent-toolkit/session_environment_invariant_test.py": {
        "source": _python(_TOOLKIT, excluded_directories=("_testing",)),
    },
    "agent-toolkit/skills/atk_mode_entry_invariant_test.py": {
        "source": _python(_TOOLKIT),
        "markdown": Scan(("agent-toolkit/skills", "agent-basics/skills", "docs/guide"), ("*.md",)),
        "readme": Scan(("agent-toolkit",), ("README.md",), recursive=False),
    },
    "agent-toolkit/storage_locations_invariant_test.py": {
        "source": _python(_TOOLKIT, excluded_directories=("_testing",)),
        "retention": _python(
            _TOOLKIT, "agent-toolkit/skills", "agent-toolkit/scripts", "scripts", excluded_directories=("_testing",)
        ),
    },
    "agent-toolkit/fixed_wait_limit_invariant_test.py": {
        "source": Scan(names=("*_test.py", "*_test_helpers.py", "*_test_support.py", "conftest.py"), mode="tracked"),
        "testing": Scan((f"{_TOOLKIT}/_testing",), ("*.py",), ("*_test.py",), mode="tracked"),
    },
    "agent-toolkit/browser_measurement_invariant_test.py": {
        "source": Scan((f"{_TOOLKIT}/_atk/serve",), ("browser_*_test.py",), mode="tracked"),
        "testing": Scan((f"{_TOOLKIT}/_testing",), ("*.py",), ("*_test.py",), mode="tracked"),
    },
    "agent-toolkit/unused_definition_invariant_test.py": {
        "definitions": Scan(
            (_TOOLKIT, "pytools"),
            ("*.py",),
            ("*_test.py", "conftest.py", "*_test_helpers.py", "*_test_support.py"),
            ("_testing",),
            mode="tracked-and-untracked",
        ),
        "source": Scan(
            ("",),
            ("*.py", "*.toml", "*.json", "*.yaml", "*.yml", "*.tmpl", "*.sh", "*.ps1", "*.cmd", "*.ts", "*.tsx", "*.js"),
            ("*_test.py", "conftest.py", "*_test_helpers.py", "*_test_support.py", "*.test.ts", "*.test.tsx"),
            ("_testing", "review_eval_materials"),
            mode="tracked",
        ),
    },
    "agent-toolkit/subprocess_encoding_invariant_test.py": {
        "source": _python(_TOOLKIT, "agent-toolkit/scripts", "agent-toolkit/skills", excluded_directories=("tests",)),
    },
    "agent_basics_standalone_invariant_test.py": {
        "source": Scan(_DOC_ROOTS, ("*.md",), mode="tracked-and-untracked"),
        "distributed": Scan(("agent-basics/skills",), ("*.md",)),
        "names": Scan(_DOC_ROOTS, ("*-delivery-*.md",), mode="tracked-and-untracked", name_regex=r".*-delivery-\d+\.md"),
        "toolkit-skills": Scan(("agent-toolkit/skills",), ("SKILL.md",)),
    },
    "defined_names_invariant_test.py": {"skills": Scan(("agent-toolkit/skills",), ("*.md",))},
    "guide_size_invariant_test.py": {"source": Scan(("docs/guide",), ("*.md",), ("ai-vocabulary-posts.md",))},
    "markdown_link_anchor_invariant_test.py": {"source": Scan(names=("*.md",), mode="tracked")},
    "pytest_fixture_registration_invariant_test.py": {
        "names": Scan(names=("*conftest.py",), mode="tracked-and-untracked"),
        "source": Scan(("", "agent-toolkit"), ("conftest.py",), recursive=False),
    },
    "regex_word_boundary_invariant_test.py": {
        "source": Scan(
            ("agent-toolkit", "pytools", "libexec", "scripts"),
            ("*.py",),
            ("*_test.py", "*_test_helpers.py"),
            ("_testing",),
            mode="tracked",
        ),
    },
    "subprocess_stop_invariant_test.py": {
        "source": Scan(
            ("agent-toolkit", "pytools", "libexec", "scripts"),
            ("*.py",),
            ("*_test.py", "*_test_helpers.py"),
            ("_testing",),
            mode="tracked",
        ),
    },
    "test_import_resolution_invariant_test.py": {
        "source": Scan(names=("*_test.py", "*conftest.py"), mode="tracked"),
    },
    "custom_linters_invariant_test.py": {
        "source": Scan(
            ("agent-toolkit", ".chezmoi-source/dot_agents", ".chezmoi-source/dot_claude", ".claude/skills"),
            ("*.md", "*_test.py"),
            mode="tracked",
        ),
        "root": Scan(names=("AGENTS.md",), recursive=False, mode="tracked"),
    },
    "norm_size_budget_invariant_test.py": {
        "source": Scan(("agent-toolkit/skills",), ("*.md",)),
        "all-repos": Scan(("agent-toolkit/skills/process-wi",), ("*.md",)),
    },
    "sync_generated_files_invariant_test.py": {"source": Scan(("agent-toolkit/skills",), mode="tracked")},
}


def scan_files(test_file: str, kind: str = "source", *, repository: Path | None = None) -> list[Path]:
    root = find_dotfiles_root()
    if root is None:
        raise ValueError("走査範囲を使うdotfiles作業ツリーを取得できない")
    test = Path(test_file).resolve().relative_to(root).as_posix()
    return SCANS[test][kind].files(root if repository is None else repository)


def local_import_exists(directory: Path, name: str) -> bool:
    return (directory / f"{name}.py").is_file() or (directory / name).is_dir()
