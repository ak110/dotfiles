# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
# pylint: disable=protected-access
"""dispatch_file_checksの契約テスト。"""

import json

import pytest

from agent_toolkit._testing.dispatch_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.helpers import auto_message_opening_attributes
from agent_toolkit._testing.pretooluse_support import _additional_context, _agent_messages, _run, _user_facing_payload


class TestMojibakeCheck:
    def test_user_facing_text_with_mojibake_is_warned(self):
        result = _run({"tool_name": "ExitPlanMode", "tool_input": {"plan": "内容を確認" + chr(0xFFFD) + "してください。"}})
        assert result.returncode == 0
        context = _additional_context(result)
        assert "U+FFFD" in context
        assert "U+FFFDを意図した文字へ置き換えて再実行" in context

    def test_write_with_mojibake(self):
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "/tmp/a.txt", "content": "hello \ufffd world"}})
        assert result.returncode == 0
        context = _additional_context(result)
        assert "U+FFFD" in context

        assert auto_message_opening_attributes(context) == {"source": "pretooluse", "kind": "warn"}
        assert "U+FFFDを意図した文字へ置き換えて再実行" in context
        assert context.endswith("</atk-auto>")

    def test_edit_with_mojibake(self):
        result = _run(
            {
                "tool_name": "Edit",
                "tool_input": {"file_path": "/tmp/a.txt", "old_string": "foo", "new_string": "bar\ufffd"},
            }
        )
        assert result.returncode == 0
        assert "U+FFFD" in _additional_context(result)

    def test_multiedit_with_mojibake(self):
        result = _run(
            {
                "tool_name": "MultiEdit",
                "tool_input": {
                    "file_path": "/tmp/a.txt",
                    "edits": [
                        {"old_string": "a", "new_string": "b"},
                        {"old_string": "c", "new_string": "\ufffd"},
                    ],
                },
            }
        )
        assert result.returncode == 0
        assert "U+FFFD" in _additional_context(result)

    def test_old_string_mojibake_is_allowed(self):
        result = _run(
            {
                "tool_name": "Edit",
                "tool_input": {"file_path": "/tmp/a.txt", "old_string": "破損した\ufffd文字", "new_string": "破損した文字"},
            }
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"


class TestPs1EolCheck:
    """PowerShell ファイルへの LF-only 書き込み検出（警告）。"""

    def test_ps1_with_lf_only_warns(self):
        content = "Set-StrictMode\nWrite-Host 'x'\n"
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "C:/x/a.ps1", "content": content}})
        assert result.returncode == 0
        context = _additional_context(result)
        assert "`LF`だけの内容" in context
        assert "`UTF-8`の`BOM`が失われて日本語が文字化け" in context
        assert "*.ps1 text eol=crlf" in context
        assert "`agent-basics:coding-standards/references/encoding.md`「書込ツールの改行・BOM保全」に従い" in context
        assert "既存ファイルには`Edit`ツールを使" in context

    def test_ps1_tmpl_edit_with_lf_only_allowed(self, tmp_path):
        """Edit は内部的に CRLF を維持するため、LF-only でもブロックしない。"""
        content = "Set-StrictMode\n{{ .chezmoi.homeDir }}\n"
        result = _run(
            {"cwd": str(tmp_path), "tool_name": "Edit", "tool_input": {"file_path": "./a.ps1.tmpl", "new_string": content}}
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_ps1_tmpl_write_with_lf_only_warns(self):
        """Write は LF のまま書き込むため警告する。"""
        content = "Set-StrictMode\n{{ .chezmoi.homeDir }}\n"
        result = _run({"tool_name": "Write", "tool_input": {"file_path": "./a.ps1.tmpl", "content": content}})
        assert result.returncode == 0
        assert "`LF`だけの内容" in _additional_context(result)

    def test_ps1_with_crlf_allowed(self, tmp_path):
        content = "Set-StrictMode\r\nWrite-Host 'x'\r\n"
        result = _run({"cwd": str(tmp_path), "tool_name": "Write", "tool_input": {"file_path": "a.ps1", "content": content}})
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_non_ps1_with_lf_only_allowed(self, tmp_path):
        """対象拡張子でなければ LF-only は関知しない。"""
        result = _run(
            {"cwd": str(tmp_path), "tool_name": "Write", "tool_input": {"file_path": "a.txt", "content": "hello\nworld\n"}}
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_ps1_single_line_edit_allowed(self, tmp_path):
        result = _run(
            {
                "cwd": str(tmp_path),
                "tool_name": "Edit",
                "tool_input": {"file_path": "a.ps1", "old_string": "Old", "new_string": "New"},
            }
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"


class TestLockfilesCheck:
    @pytest.mark.parametrize(
        "file_path",
        [
            "uv.lock",
            "/home/user/proj/uv.lock",
            "pnpm-lock.yaml",
            "sub/pnpm-lock.yaml",
            "package-lock.json",
            "yarn.lock",
            "Cargo.lock",
            "crates/sub/Cargo.lock",
            "mise.lock",
            ".venv/lib/python3.12/site-packages/x.py",
            "node_modules/pkg/index.js",
        ],
    )
    def test_write_warned(self, file_path: str):
        result = _run({"tool_name": "Write", "tool_input": {"file_path": file_path, "content": "x"}})
        assert result.returncode == 0
        context = _additional_context(result)
        assert "直接編集" in context

    def test_edit_cargo_lock_warned(self):
        result = _run(
            {
                "tool_name": "Edit",
                "tool_input": {"file_path": "Cargo.lock", "old_string": "a", "new_string": "b"},
            }
        )
        assert result.returncode == 0
        context = _additional_context(result)
        assert "cargo add" in context

    def test_normal_file_allowed(self, tmp_path):
        result = _run({"cwd": str(tmp_path), "tool_name": "Write", "tool_input": {"file_path": "uv.lock.bak", "content": "x"}})
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"


class TestManifestCheck:
    """manifest 手編集の警告 (warn のみ、exit code は 0)。

    lockfileとの同期が失われるのは依存の節を変える編集に限るため、
    その節へ触れない編集では通知しない。
    """

    def test_pyproject_toml_dependency_edit_warns(self):
        result = _run(
            {
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": "pyproject.toml",
                    "old_string": "a",
                    "new_string": 'dependencies = ["httpx"]',
                },
            }
        )
        assert result.returncode == 0
        assert "pyproject.toml" in _additional_context(result)
        assert "uv add" in _additional_context(result)

        assert result.stderr == ""

    def test_pyproject_toml_tool_section_edit_is_silent(self):
        result = _run(
            {
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": "pyproject.toml",
                    "old_string": 'version = "1.0.0"',
                    "new_string": 'version = "1.0.1"',
                },
            }
        )
        assert result.returncode == 0
        assert "pyproject.toml" not in _agent_messages(result)

    def test_package_json_warns(self):
        result = _run(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": "app/package.json", "content": '{"dependencies": {"x": "1"}}'},
            }
        )
        assert result.returncode == 0
        assert "package.json" in _additional_context(result)
        assert "pnpm add" in _additional_context(result)

    def test_normal_file_no_warn(self, tmp_path):
        result = _run({"cwd": str(tmp_path), "tool_name": "Write", "tool_input": {"file_path": "foo.txt", "content": "x"}})
        assert result.returncode == 0
        assert _agent_messages(result).strip() == ""


def _assert_confirmation_denied(result):
    assert result.returncode == 0
    specific = json.loads(result.stdout)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    return specific["permissionDecisionReason"]


class TestUserFacingTextChecks:
    @pytest.mark.parametrize(
        ("field", "text", "warned"),
        [
            ("label", "24KiB (Recommended)", False),
            ("label", "pnpm (Recommended)", False),
            ("label", "v2 (Recommended)", False),
            ("label", "Use defaults (Recommended)", True),
            ("label", "(Recommended) pnpm", True),
            ("question", "pnpm (Recommended)", True),
            ("header", "pnpm (Recommended)", True),
            ("description", "pnpm (Recommended)", True),
            ("plan", "pnpm (Recommended)", True),
        ],
    )
    def test_recommended_suffix_is_excluded_only_from_label(self, field, text, warned):
        result = _run(_user_facing_payload(field, text))
        assert result.returncode == 0
        assert not result.stderr
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"
        assert ("入力欄" in specific.get("additionalContext", "")) is warned

    def test_recommended_label_keeps_mojibake_warning(self):
        result = _run(_user_facing_payload("label", "日本語の�本文 (Recommended)"))
        assert result.returncode == 0
        assert "U+FFFD" in _additional_context(result)

    @pytest.mark.parametrize("tool_name", ["AskUserQuestion", "ExitPlanMode"])
    def test_user_facing_prose_errors_are_not_blocked(self, tool_name: str) -> None:
        body = "日本語の�本文に가が混入し、atk wi addの契約へ触れる。"
        tool_input = (
            {"plan": body}
            if tool_name == "ExitPlanMode"
            else {
                "questions": [
                    {
                        "question": f"確認区分: 選好: 対象範囲\n{body}",
                        "header": body,
                        "options": [{"label": body, "description": body}],
                    }
                ]
            }
        )

        result = _run({"tool_name": tool_name, "tool_input": tool_input})

        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"
        assert "[block]" not in result.stderr

    @pytest.mark.parametrize("count", [1, 2])
    def test_missing_confirmation_subject_is_blocked(self, count: int) -> None:
        payload = _user_facing_payload("label", "配らない（推奨）")
        questions = payload["tool_input"]["questions"]
        questions *= count
        for question in questions:
            question["question"] = "全環境に配りますか。"

        result = _run(payload)

        reason = _assert_confirmation_denied(result)
        assert "質問1" in reason
        assert ("質問2" in reason) is (count == 2)
        assert "送り直す" in reason
        assert "回答前に進めない" in reason
        assert "認可を要する操作" in reason and "edit" in reason
        assert "費用" in reason and "取り下げる" in reason

    def test_mixed_confirmation_subjects_only_identify_question_to_fix(self) -> None:
        payload = _user_facing_payload("question", "確認区分: 認可: 外部サービスの設定変更")
        questions = payload["tool_input"]["questions"]
        assert _run(payload).returncode == 0
        questions.append({**questions[0], "question": "確認区分: 選好:"})

        result = _run(payload)
        reason = _assert_confirmation_denied(result)
        assert "質問1" not in reason
        assert "質問2" in reason

        questions[1]["question"] = "確認区分: 選好: 通知先"
        assert _run(payload).returncode == 0

    @pytest.mark.parametrize("field", ["question", "header", "label", "description", "plan"])
    def test_checks_each_user_facing_field(self, field: str) -> None:
        result = _run(_user_facing_payload(field, "日本語の�本文"))

        assert result.returncode == 0
        assert "U+FFFD" in _additional_context(result)

    @pytest.mark.parametrize(
        "payload",
        [
            {"tool_name": "AskUserQuestion", "tool_input": {"questions": "invalid"}},
            {"tool_name": "AskUserQuestion", "tool_input": {"questions": []}},
            {
                "tool_name": "AskUserQuestion",
                "tool_input": {
                    "questions": [{"question": "確認区分: 選好: 対象範囲\n質問文", "header": "見出し", "options": "invalid"}]
                },
            },
            _user_facing_payload("question", "確認区分: 選好: 対象範囲\n確認する対象を選択してください。"),
            {"tool_name": "ExitPlanMode", "tool_input": {"plan": "計画に従って実装する。"}},
        ],
    )
    def test_malformed_empty_or_clean_input_is_silent(self, payload: dict) -> None:
        result = _run(payload)
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""
