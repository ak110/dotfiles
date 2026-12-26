import json
import pathlib
import shutil
import subprocess

import pytest
from agent_toolkit._testing import fork_runner as _fork_runner

from pytools.claude_hook import pretooluse

_SCRIPT = pathlib.Path(__file__).resolve().parent / "__init__.py"
_DOTFILES_ROOT = pathlib.Path(__file__).resolve().parents[2]
_AT_DIR = _DOTFILES_ROOT / "agent-toolkit"
_TOOLKIT_PREFIX = "agent-" + "toolkit"


def _run(payload: object, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return _fork_runner.run_script(_SCRIPT, argv=("pretooluse",), input=text, env=env)


def _get_additional_context(result: subprocess.CompletedProcess[str]) -> str:
    if not result.stdout.strip():
        return ""
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return ""
    return data.get("hookSpecificOutput", {}).get("additionalContext", "")


class TestPs1DirectivesBlock:
    _OK_HEADER = "Set-StrictMode -Version Latest\r\n$ErrorActionPreference = 'Stop'\r\n"

    # test-copy-contract: 両ディレクティブを欠くWrite入力に対し、非遮断の終了0と両欠落名を含む警告JSONを観測する。
    @pytest.mark.parametrize("file_path", ["a.ps1", "scripts/foo.ps1.tmpl", "C:/x/setup.ps1"])
    def test_missing_both_warns(self, file_path: str):
        result = _run({"tool_name": "Write", "tool_input": {"file_path": file_path, "content": "Write-Host 'x'\r\n"}})
        assert result.returncode == 0
        message = _get_additional_context(result)
        assert "Set-StrictMode" in message
        assert "ErrorActionPreference" in message

    # test-copy-contract: ErrorActionPreferenceだけを持つ入力に対し、欠けたStrictModeの警告を観測する。
    def test_missing_only_strict_mode_warns(self):
        content = "$ErrorActionPreference = 'Stop'\r\nWrite-Host 'x'\r\n"
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "a.ps1", "content": content}})
        assert result.returncode == 0
        assert "Set-StrictMode" in _get_additional_context(result)

    # test-copy-contract: StrictModeだけを持つ入力に対し、欠けたErrorActionPreferenceの警告を観測する。
    def test_missing_only_error_action_warns(self):
        content = "Set-StrictMode -Version Latest\r\nWrite-Host 'x'\r\n"
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "a.ps1", "content": content}})
        assert result.returncode == 0
        assert "ErrorActionPreference" in _get_additional_context(result)

    def test_both_present_at_top_allowed(self):
        result = _run(
            {"tool_name": "Write", "tool_input": {"file_path": "a.ps1", "content": self._OK_HEADER + "Write-Host 'x'\r\n"}}
        )
        assert result.returncode == 0

    def test_both_present_after_comment_block_allowed(self):
        comments = "\r\n".join(f"# comment {i}" for i in range(20)) + "\r\n"
        content = comments + self._OK_HEADER + "Write-Host 'x'\r\n"
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "a.ps1", "content": content}})
        assert result.returncode == 0

    def test_bom_prefixed_template_allowed(self):
        content = "\ufeff" + self._OK_HEADER + "{{ .chezmoi.homeDir }}\r\n"
        result = _run({"tool_name": "Edit", "tool_input": {"file_path": "a.ps1.tmpl", "old_string": "x", "new_string": "y"}})

        assert result.returncode == 0
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "a.ps1.tmpl", "content": content}})
        assert result.returncode == 0

    # test-copy-contract: 有効ディレクティブが検査範囲外にある入力を作り、警告される境界を観測する。
    def test_directives_after_50_lines_warns(self):
        padding = "\r\n".join(f"# pad {i}" for i in range(60)) + "\r\n"
        content = padding + self._OK_HEADER
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "a.ps1", "content": content}})
        assert result.returncode == 0
        assert "Set-StrictMode" in _get_additional_context(result)

    def test_edit_skipped(self):
        result = _run(
            {
                "tool_name": "Edit",
                "tool_input": {"file_path": "a.ps1", "old_string": "Old", "new_string": "New"},
            }
        )
        assert result.returncode == 0

    def test_multiedit_skipped(self):
        result = _run(
            {
                "tool_name": "MultiEdit",
                "tool_input": {
                    "file_path": "a.ps1",
                    "edits": [{"old_string": "a", "new_string": "b"}],
                },
            }
        )
        assert result.returncode == 0

    def test_non_ps1_skipped(self):
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "a.sh", "content": "echo hi\n"}})
        assert result.returncode == 0

    # test-copy-contract: コメント内にだけディレクティブ名がある入力を与え、実設定と誤認しない警告を観測する。
    def test_directive_in_comment_warns(self):
        content = "# TODO: add Set-StrictMode -Version Latest and $ErrorActionPreference = 'Stop'\r\nWrite-Host 'x'\r\n"
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "a.ps1", "content": content}})
        assert result.returncode == 0
        message = _get_additional_context(result)
        assert "Set-StrictMode" in message
        assert "ErrorActionPreference" in message

    # test-copy-contract: インデントされた入力を与え、全体へ有効な行頭設定と誤認しない警告を観測する。
    def test_indented_directive_warns(self):
        content = "    " + self._OK_HEADER + "Write-Host 'x'\r\n"
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "a.ps1", "content": content}})
        assert result.returncode == 0
        assert "Set-StrictMode" in _get_additional_context(result)

    def test_directive_with_extra_spaces_allowed(self):
        content = "Set-StrictMode  -Version  Latest\r\n$ErrorActionPreference  =  'Stop'\r\nWrite-Host 'x'\r\n"
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "a.ps1", "content": content}})
        assert result.returncode == 0


class TestAgentToolkitDotfilesNamesCheck:
    # test-copy-contract: 配布対象のWriteに個人固有名を入力し、その対象語・命令形・通知sourceを含む警告を観測する。
    @pytest.mark.parametrize(
        "name",
        [
            "operate-ak110-projects",
            "pytools-edit",
            "psgrep",
            "agent_toolkit_bump",
            "update_dotfiles",
            "sync_report",
            "glatasks",
            "gv",
            "lc",
            "smpr",
        ],
    )
    def test_warn_when_target_is_in_agent_toolkit_with_specific_name(self, name: str):
        target = str(_AT_DIR / "skills" / "example" / "SKILL.md")
        result = _run(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": target, "content": f"See {name} for details."},
            }
        )
        assert result.returncode == 0
        message = _get_additional_context(result)
        assert name in message
        assert "再編集してください" in message
        assert '<atk-auto source="dotfiles/claude_hook_pretooluse"' in message

    # test-copy-contract: 規範を持つ入口のスキルへのEditのnew_stringを入力し、個人固有名の警告を観測する。
    def test_warn_in_agent_toolkit_entry_skill(self):
        target = str(_AT_DIR / "skills" / "atk-mode" / "SKILL.md")
        result = _run(
            {
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": target,
                    "old_string": "x",
                    "new_string": "Refer to glatasks for details.",
                },
            }
        )
        assert result.returncode == 0
        assert "glatasks" in _get_additional_context(result)

    # test-copy-contract: 複数編集に無害な文と個人固有名を混在させ、後者が警告される結果を観測する。
    def test_warn_in_multiedit(self):
        target = str(_AT_DIR / "skills" / "example" / "SKILL.md")
        result = _run(
            {
                "tool_name": "MultiEdit",
                "tool_input": {
                    "file_path": target,
                    "edits": [
                        {"old_string": "a", "new_string": "harmless"},
                        {"old_string": "c", "new_string": "See smpr usage."},
                    ],
                },
            }
        )
        assert result.returncode == 0
        assert "smpr" in _get_additional_context(result)

    @pytest.mark.parametrize("linked", [False, True])
    def test_every_distributed_plugin_is_checked_in_each_worktree(self, tmp_path: pathlib.Path, linked: bool) -> None:
        manifest = pathlib.Path(".claude-plugin") / "marketplace.json"
        root = _DOTFILES_ROOT
        if linked:
            root = tmp_path / "lane"
            (root / manifest).parent.mkdir(parents=True)
            shutil.copy(_DOTFILES_ROOT / manifest, root / manifest)
        plugins = json.loads((_DOTFILES_ROOT / manifest).read_text(encoding="utf-8"))["plugins"]
        assert {plugin["name"] for plugin in plugins} >= {"agent-basics", "agent-toolkit"}

        def warned(path: pathlib.Path, content: str) -> str:
            return _get_additional_context(
                _run({"tool_name": "Write", "tool_input": {"file_path": str(path), "content": content}})
            )

        for plugin in plugins:
            assert "glatasks" in warned(root / plugin["source"] / "skills/example/SKILL.md", "See glatasks")
            assert not warned(root / plugin["source"] / "skills/example/SKILL.md", "`quint verify`で確かめる")
        assert not warned(root / "docs/example.md", "See glatasks")

    def test_unreadable_marketplace_keeps_other_checks_working(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / ".claude-plugin").mkdir()
        (tmp_path / ".claude-plugin/marketplace.json").write_text("<<<<<<< HEAD", encoding="utf-8")
        assert not pretooluse._is_in_distribution(str(tmp_path / "agent-toolkit/a.md"), tmp_path)

    def test_non_plan_file_still_uses_distribution_check(self) -> None:
        name = "agent" + "_toolkit_bump"
        target = str(_DOTFILES_ROOT / "agent-toolkit" / "skills" / "example" / "SKILL.md")
        result = _run({"tool_name": "Write", "tool_input": {"file_path": target, "content": name}})
        assert result.returncode == 0
        assert name in result.stdout

    # test-copy-contract: OSS個人プロジェクト名を配布文面へ入力し、参照の意図確認を求める警告を観測する。
    @pytest.mark.parametrize("name", ["pyfltr", "pytilpack"])
    def test_warn_when_target_is_in_agent_toolkit(self, name: str):
        target = str(_AT_DIR / "skills" / "example" / "SKILL.md")
        result = _run(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": target, "content": f"See {name} for details."},
            }
        )
        assert result.returncode == 0
        msg = _get_additional_context(result)
        assert name in msg
        assert "warn" in msg.lower()

    # test-copy-contract: 個人固有名とOSS名を同じ入力に混在させ、両方が警告本文へ届くことを観測する。
    def test_specific_and_oss_names_are_reported_together(self):
        target = str(_AT_DIR / "skills" / "example" / "SKILL.md")
        result = _run(
            {
                "tool_name": "Write",
                "tool_input": {
                    "file_path": target,
                    "content": "Use pyfltr alongside glatasks tooling.",
                },
            }
        )
        assert result.returncode == 0
        message = _get_additional_context(result)
        assert "glatasks" in message
        assert "pyfltr" in message

    def test_outside_distribution_silently_allowed(self):
        target = str(_DOTFILES_ROOT / "scripts" / "fictional.py")
        result = _run(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": target, "content": "Refer to glatasks and gv."},
            }
        )
        assert result.returncode == 0
        assert result.stdout == ""

    def test_relative_path_silently_allowed(self):
        result = _run(
            {
                "tool_name": "Write",
                "tool_input": {
                    "file_path": f"{_TOOLKIT_PREFIX}/skills/example/SKILL.md",
                    "content": "Refer to glatasks.",
                },
            }
        )
        assert result.returncode == 0
        assert result.stdout == ""

    def test_word_boundary_avoids_substring_match(self):
        target = str(_AT_DIR / "skills" / "example" / "SKILL.md")
        result = _run(
            {
                "tool_name": "Write",
                "tool_input": {
                    "file_path": target,
                    "content": "Use pygvX-extension and pylcY-tool.",
                },
            }
        )
        assert result.returncode == 0
        assert result.stdout == ""

    def test_clean_content_silently_allowed(self):
        target = str(_AT_DIR / "skills" / "example" / "SKILL.md")
        result = _run(
            {
                "tool_name": "Write",
                "tool_input": {
                    "file_path": target,
                    "content": "Plain documentation without project-specific references.",
                },
            }
        )
        assert result.returncode == 0
        assert result.stdout == ""

    def test_old_string_not_inspected(self):
        target = str(_AT_DIR / "skills" / "example" / "SKILL.md")
        result = _run(
            {
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": target,
                    "old_string": "Refer to glatasks for details.",
                    "new_string": "Refer to the upstream project.",
                },
            }
        )
        assert result.returncode == 0
        assert result.stdout == ""


class TestGeneralBehavior:
    @pytest.mark.parametrize(
        "payload",
        [
            {"tool_name": "Bash", "tool_input": {"command": "echo test"}},
            {"tool_name": "Write"},
            {"tool_name": "Write", "tool_input": {"file_path": "a.txt", "content": "こんにちは世界"}},
        ],
    )
    def test_allowed(self, payload: dict):
        result = _run(payload)
        assert result.returncode == 0

    def test_invalid_json(self):
        result = _run("this is not json")
        assert result.returncode == 0


def test_internal_module_names_exclude_single_words_and_distributed_modules(tmp_path: pathlib.Path) -> None:
    internal = tmp_path / "pytools" / "_internal"
    internal.mkdir(parents=True)
    for name in ("sync_report.py", "common.py", "file_lock.py", "_test_helpers.py", "sync_report_test.py"):
        (internal / name).write_text("", encoding="utf-8")
    package = tmp_path / "agent-toolkit" / "agent_toolkit" / "_common"
    package.mkdir(parents=True)
    (package / "file_lock.py").write_text("", encoding="utf-8")

    assert pretooluse._list_internal_modules(internal, package.parent) == {"sync_report"}
