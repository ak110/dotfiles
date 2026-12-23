"""agent-toolkit/agent_toolkit/_common/shell_segments.py のテスト。

実行位置の抽出とセグメント分割（heredoc本文の扱いを含む）の挙動を検証する。
"""

from __future__ import annotations

import pytest

from agent_toolkit._common.heredocs import heredoc_bodies, mask_heredoc_bodies
from agent_toolkit._common.shell_segments import (
    ExecutionSegment,
    extract_execution_segments,
    resolve_execution_segment,
    shell_execution_target,
    split_bash_segments,
)

_TOOLKIT_PREFIX = "agent-" + "toolkit"


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (["-co", "pipefail", "printf marker"], ("command", "printf marker")),
        (["-cO", "extglob", "printf marker"], ("command", "printf marker")),
        (["-o", "pipefail", "-c", "printf marker"], ("command", "printf marker")),
        (["-c", "-o", "pipefail", "printf marker"], ("command", "printf marker")),
        (["--rcfile", "data", "-c", "printf marker", "script.py"], ("command", "printf marker")),
        (["-c", "printf marker", "-o", "pipefail"], ("command", "printf marker")),
        (["--", "script.sh", "-c", "data"], ("script", "script.sh")),
        (["script.sh", "-c", "data"], ("script", "script.sh")),
        (["-c"], None),
        (["--rcfile"], None),
        (["--unknown", "data", "-c", "printf marker"], None),
        (["-s", "script.sh"], None),
    ],
)
def test_shell_execution_target_separates_option_values_and_positional_data(
    options: list[str], expected: tuple[str, str] | None
) -> None:
    """シェルの引数仕様に従って実行対象を選び、本文の後ろのデータを再走査しない。"""
    assert shell_execution_target(["/bin/bash", *options]) == expected


def test_shell_specific_options_are_not_assumed_for_posix_shells() -> None:
    for name in ("sh", "dash"):
        assert shell_execution_target([name, "-co", "pipefail", "printf marker"]) == ("command", "printf marker")
        assert shell_execution_target([name, "-cO", "extglob", "printf marker"]) is None
        assert shell_execution_target([name, "--rcfile", "data", "-c", "printf marker"]) is None


@pytest.mark.parametrize(
    ("argv", "kind", "tokens", "directories"),
    [
        (["uvx", "--from", "pyfltr", "pyfltr", "run"], "command", ("pyfltr", "run"), ()),
        (["uv", "run", "-qm", "pyfltr", "run"], "module", ("pyfltr", "run"), ()),
        (
            ["uv", "--directory", "outer", "tool", "run", "--from=pyfltr", "python", "-I", "-mpyfltr", "run"],
            "module",
            ("pyfltr", "run"),
            ("outer",),
        ),
        (["python", "-X", "pyfltr", "-m", "other", "pyfltr", "run"], "module", ("other", "pyfltr", "run"), ()),
        (["uv", "run", "printf", "%s", "pyfltr", "run"], "command", ("printf", "%s", "pyfltr", "run"), ()),
        (["python", "--", "-m", "pyfltr", "run"], "script", ("-m", "pyfltr", "run"), ()),
    ],
)
def test_runtime_resolution_preserves_mode_and_argument_boundaries(
    argv: list[str], kind: str, tokens: tuple[str, ...], directories: tuple[str, ...]
) -> None:
    """値・モジュール・通常引数を混ぜず、起動方式とcwdの指定を消費側へ渡す。"""
    result = resolve_execution_segment(argv, runtime_options=True)
    assert result.resolved and result.tokens == tokens
    assert result.invocation_kind == kind and result.directories == directories


def test_runtime_resolution_keeps_advice_unknown_policy() -> None:
    argv = ["uvx", "--from", "pyfltr", "pyfltr", "run"]
    assert resolve_execution_segment(argv) == ExecutionSegment((), False)
    assert resolve_execution_segment(argv, runtime_options=True).tokens == ("pyfltr", "run")
    for runtime_options in (False, True):
        assert not resolve_execution_segment(["uvx", "--unknown", "pyfltr", "run"], runtime_options=runtime_options).resolved


class TestExtractExecutionSegments:
    @pytest.mark.parametrize(
        ("command", "expected", "raw"),
        [
            (
                "/repo/create_plan_files.py a b",
                ("/repo/create_plan_files.py", "a", "b"),
                ("/repo/create_plan_files.py", "a", "b"),
            ),
            (
                "uv run --no-project --script /repo/create_plan_files.py a b",
                ("/repo/create_plan_files.py", "a", "b"),
                ("uv", "run", "--no-project", "--script", "/repo/create_plan_files.py", "a", "b"),
            ),
            ("echo create_plan_files.py", ("echo", "create_plan_files.py"), ("echo", "create_plan_files.py")),
        ],
    )
    def test_execution_position_is_resolved(self, command: str, expected: tuple[str, ...], raw: tuple[str, ...]) -> None:
        assert extract_execution_segments(command) == [ExecutionSegment(expected, True, False, raw)]

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("env -u PYTHONPATH /x/atk agents wait", ("/x/atk", "agents", "wait")),
            ("env -u PYTHONPATH -u UV_PYTHON /x/atk agents wait", ("/x/atk", "agents", "wait")),
            ("env -uPYTHONPATH /x/atk", ("/x/atk",)),
            ("env --unset=PYTHONPATH /x/atk", ("/x/atk",)),
            ("env --unset PYTHONPATH /x/atk", ("/x/atk",)),
            ("env -i -0 -v FOO=1 /x/atk", ("/x/atk",)),
            ("env -i0u X /x/atk", ("/x/atk",)),
            ("env --ignore-environment --null --debug /x/atk", ("/x/atk",)),
            ("env --default-signal=PIPE --block-signal /x/atk", ("/x/atk",)),
            ("env - FOO=1 /x/atk", ("/x/atk",)),
            ("env -u X -- FOO=1 rm -rf x", ("rm", "-rf", "x")),
            ("env -u X rm -rf x", ("rm", "-rf", "x")),
        ],
    )
    def test_known_env_options_are_skipped(self, command: str, expected: tuple[str, ...]) -> None:
        [segment] = extract_execution_segments(command)
        assert segment.resolved
        assert segment.tokens == expected

    @pytest.mark.parametrize(
        "command",
        [
            "env -Z /x/atk agents wait",
            "env --unknown /x/atk",
            "env -S 'rm -rf x' /x/atk agents wait",
            "env --split-string='rm -rf x' /x/atk agents wait",
            "env --split-string 'rm -rf x' /x/atk",
            "env -iS'rm -rf x' /x/atk",
            "env -C /tmp /x/atk",
            "env --chdir=/tmp /x/atk",
            "env -u",
            "env -u X -i",
        ],
    )
    def test_split_string_chdir_and_unknown_env_options_stay_unresolved(self, command: str) -> None:
        [segment] = extract_execution_segments(command)
        assert segment == ExecutionSegment((), False, False, segment.raw_tokens)

    def test_shell_command_is_expanded_once(self) -> None:
        segments = extract_execution_segments("bash -lc 'uv run --script /repo/create_plan_files.py'")
        assert segments == [
            ExecutionSegment(
                ("/repo/create_plan_files.py",),
                True,
                False,
                ("uv", "run", "--script", "/repo/create_plan_files.py"),
            )
        ]

    def test_agent_toolkit_project_entry_is_identified(self) -> None:
        command = "uv run --project /repo/agent-toolkit --locked --no-default-groups /repo/agent-toolkit/agent_toolkit/hook.py"
        assert extract_execution_segments(command) == [
            ExecutionSegment(
                ("/repo/agent-toolkit/agent_toolkit/hook.py",),
                True,
                True,
                (
                    "uv",
                    "run",
                    "--project",
                    "/repo/agent-toolkit",
                    "--locked",
                    "--no-default-groups",
                    "/repo/agent-toolkit/agent_toolkit/hook.py",
                ),
            )
        ]

    @pytest.mark.parametrize("name", ("atk_serve_plans_remote_helper.py", "atk_serve_sessions_remote_helper.py"))
    def test_remote_helper_script_is_identified(self, name: str) -> None:
        command = f"uv run --no-project --script /repo/agent-toolkit/scripts/{name}"
        assert extract_execution_segments(command) == [
            ExecutionSegment(
                (f"/repo/agent-toolkit/scripts/{name}",),
                True,
                True,
                ("uv", "run", "--no-project", "--script", f"/repo/agent-toolkit/scripts/{name}"),
            )
        ]

    def test_other_agent_toolkit_pep723_script_is_not_identified(self) -> None:
        script = f"/repo/{_TOOLKIT_PREFIX}/scripts/other.py"
        command = f"uv run --no-project --script {script}"
        assert extract_execution_segments(command) == [
            ExecutionSegment((script,), True, False, ("uv", "run", "--no-project", "--script", script))
        ]


class TestSplitBashSegments:
    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("git log", ["git log"]),
            ("git log; git status", ["git log", "git status"]),
            ("git log && git status", ["git log", "git status"]),
            ("git log || true", ["git log", "true"]),
            ("git log | head -1", ["git log", "head -1"]),
            ("a & b", ["a", "b"]),
            ("", []),
            ("echo 'a; b' && git log", ["echo 'a; b'", "git log"]),
            ('echo "a&b" ; git log', ['echo "a&b"', "git log"]),
        ],
    )
    def test_split(self, command: str, expected: list[str]) -> None:
        assert split_bash_segments(command) == expected

    def test_heredoc_body_is_masked_and_outside_is_split(self) -> None:
        cases = [
            ("cat <<EOF && echo after\nbody && hidden\nEOF\nrg needle .", ["cat <<EOF", "echo after", "rg needle ."]),
            ("cat <<-'EOF'\n\tbody | hidden\n\tEOF\nkill 123", ["cat <<-'EOF'", "kill 123"]),
            ('cat <<"END"\nbody; hidden\nEND\ngit log', ['cat <<"END"', "git log"]),
            (
                "cat <<FIRST <<'SECOND'\nfirst && hidden\nFIRST\nsecond | hidden\nSECOND\ngit status",
                ["cat <<FIRST <<'SECOND'", "git status"],
            ),
            ("cat <<EOF\nunterminated && hidden", ["cat <<EOF"]),
            ("echo a\\ # <<EOF\nbody && hidden\nEOF\ngit status", ["echo a\\ # <<EOF", "git status"]),
        ]
        for command, expected in cases:
            masked = mask_heredoc_bodies(command)
            assert len(masked) == len(command)
            assert masked.count("\n") == command.count("\n")
            assert split_bash_segments(command) == expected

        here_string = "cat <<< 'value && literal'; git status"
        assert mask_heredoc_bodies(here_string) == here_string
        assert split_bash_segments(here_string) == ["cat <<< 'value && literal'", "git status"]

        for arithmetic in ("echo $((1 << 2)) && git status", "((value << 2)); git status"):
            assert mask_heredoc_bodies(arithmetic) == arithmetic

        comment = "echo ok # <<EOF\nnext command"
        assert mask_heredoc_bodies(comment) == comment

    @pytest.mark.parametrize(
        ("command", "bodies"),
        [
            ("git commit -m \"件名\n\n本文\"; cat <<'EOF'\nbody\nEOF", ["body\n"]),
            ("x=$(echo \"a\nb\") && cat <<'EOF'\nbody\nEOF", ["body\n"]),
            ("cat <<'EOF' | sh -c \"a\nb\"\nbody\nEOF", ["body\n"]),
            ("git commit -m \"$(cat <<'EOF'\nit's \"body\n)\nEOF\n)\" && cat <<EOF\nnext\nEOF", ["it's \"body\n)\n", "next\n"]),
            ("echo $'it\\'s\n'; cat <<EOF\nbody\nEOF", ["body\n"]),
            ('echo "${x:-it\'s}"; cat <<EOF\nbody\nEOF', ["body\n"]),
            ("echo 'a\nb <<EOF\nc'; git status\nEOF", []),
            ('echo "$((1 << 2))\n"; git status\n2', []),
        ],
    )
    def test_quotes_and_substitutions_are_kept_across_lines(self, command: str, bodies: list[str]) -> None:
        assert [command[body.start : body.end] for body in heredoc_bodies(command)] == bodies

    @pytest.mark.parametrize(
        ("operator", "terminator"),
        [
            ("<<EOF", "EOF"),
            ("<<'EOF'", "EOF"),
            ('<<"EOF"', "EOF"),
            ("<<\\EOF", "EOF"),
            ('<<E"OF"', "EOF"),
            ("<<'E'OF", "EOF"),
            ("<<-EOF", "\tEOF"),
            ("<<-\\EOF", "\tEOF"),
        ],
    )
    @pytest.mark.parametrize(
        "body",
        ["`pkill -f a`", "$(pkill -f a)", "\\`pkill\\` \\$(pkill)", "$HOME ${HOME}", "$((1 + 2))"],
    )
    def test_heredoc_delimiter_quoting_matrix(self, operator: str, terminator: str, body: str) -> None:
        indent = "\t" if operator.startswith("<<-") else ""
        command = f"cat {operator}\n{indent}{body}\n{terminator}\npkill -f worker"
        assert split_bash_segments(command) == [f"cat {operator}", "pkill -f worker"]
        assert [segment.tokens[0] for segment in extract_execution_segments(command)] == ["cat", "pkill"]

    def test_unescaped_newlines_split_top_level_commands(self) -> None:
        command = "atk review-table --help\necho add\natk review-table add --help"
        assert split_bash_segments(command) == [
            "atk review-table --help",
            "echo add",
            "atk review-table add --help",
        ]

    def test_control_keyword_used_as_argument_does_not_open_a_structure(self) -> None:
        assert split_bash_segments("echo for\ngit status") == ["echo for", "git status"]

    def test_line_continuation_and_nested_newlines_are_not_split(self) -> None:
        assert split_bash_segments("echo alpha \\\nbeta") == ["echo alpha \\\nbeta"]
        assert split_bash_segments("echo $(printf 'a\\nb')\necho done") == ["echo $(printf 'a\\nb')", "echo done"]

    @pytest.mark.parametrize(
        "command",
        [
            "for item in a b\ndo\necho $item\ndone",
            "while true\ndo\necho wait\ndone",
            "if true\nthen\necho yes\nfi",
            "case x in\nx) echo yes ;;\nesac",
        ],
    )
    def test_control_structure_newlines_remain_in_one_outer_segment(self, command: str) -> None:
        assert "\n" in split_bash_segments(command)[0]
