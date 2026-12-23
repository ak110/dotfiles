from __future__ import annotations

import pytest

from agent_toolkit._common.bash_invocations import extract_bash_effects, extract_bash_invocations


@pytest.mark.parametrize(
    "command, expected",
    [
        ("GIT_DIR=/repo/.git git status", [("GIT_DIR=/repo/.git",)]),
        ("env GIT_WORK_TREE=/repo git status", [("GIT_WORK_TREE=/repo",)]),
        ("GIT_DIR=/repo/.git bash -c 'env NAME=value git status'", [("GIT_DIR=/repo/.git", "NAME=value")]),
        ("NAME=value git status; git diff", [("NAME=value",), ()]),
        ("echo GIT_DIR=data; git status", [(), ()]),
    ],
)
def test_execution_prefix_assignments_are_retained(command: str, expected: list[tuple[str, ...]]) -> None:
    """前置代入は子シェルへ継承し、通常引数や後続の独立した実行へ混入させない。"""
    assert [item.environment_assignments for item in extract_bash_invocations(command)] == expected


def test_assignment_only_effect_retains_environment_metadata() -> None:
    effects = extract_bash_effects("GIT_DIR=/repo/.git; git status")
    assert not effects[0].execution_known
    assert effects[0].environment_assignments == ("GIT_DIR=/repo/.git",)
    assert not effects[1].environment_assignments


@pytest.mark.parametrize(
    "command, names",
    [
        ("for item in one two; do atk wi list; done", ["atk"]),
        ("for ((i=0;i<2;i++)); do atk wi list; done", ["atk"]),
        ("select item in one two; do atk wi list; done", ["atk"]),
        ("while test -f marker; do atk wi list; done", ["test", "atk"]),
        ("until test -f marker; do atk wi list; done", ["test", "atk"]),
        (
            "if test -f marker; then atk wi list; elif test -d marker; then git status; else cat marker; fi",
            ["test", "atk", "test", "git", "cat"],
        ),
        ("case value in one|two) atk wi list;; *) git status;; esac", ["atk", "git"]),
        (
            "for item in one; do if test -f marker; then while test -d marker; do atk wi list; done; fi; done",
            ["test", "test", "atk"],
        ),
        ("printf '%s' 'if atk wi list; then'; cat <<'END'\natk wi list\nEND\n", ["printf", "cat"]),
        ("unused() { atk wi list; }; git status", ["git"]),
        ("function unused { atk wi list; }; git status", ["git"]),
        ("function unused() { atk wi list; }; git status", ["git"]),
        ("unused()\n{ atk wi list; }; git status", ["git"]),
        ("unused() (atk wi list); git status", ["git"]),
        ("case value in (one) atk wi list;& two) git status;;& *) cat marker;; esac", ["atk", "git", "cat"]),
        ("((atk++)); git status", ["git"]),
        ("find . -name '*.md' -exec cat {} \\;; git commit -m x", ["find", "git"]),
        ("find . -type f -exec wc -c {} + | head; git status", ["find", "head", "git"]),
        ("pytest {agents_wait,wait}_test.py; git status", ["pytest", "git"]),
        ("{ find . -exec cat {} +; }; { git status; }", ["find", "git"]),
        ("{ if test -f a; then git status; fi }; cat b", ["test", "git", "cat"]),
        ("unused() { find . -exec cat {} +; }; git status", ["git"]),
        ("items=(a 'b)' \"$c\"); items+=(d); git status", ["git"]),
        ('items=(\n a\n "$(git log)"\n); cat b', ["git", "cat"]),
        ("declare -A map=([a]=1); git status", ["declare", "git"]),
        ("[[ $x =~ ^(a|b)$ && -n $y ]] && git status", ["[[", "git"]),
        ("if [[ ( -f a ) ]]; then git status; fi", ["[[", "git"]),
        ("echo $'it\\'s'; git status", ["echo", "git"]),
        ("if { test -f a; } then git status; fi", ["test", "git"]),
        ("while { true; }; do { git status; } done", ["true", "git"]),
        ("for item in one; do $command wi list; done", []),
        ("for item in one; do atk wi list", []),
        ("if test -f marker; then atk wi list", []),
        ("while test -f marker; do atk wi list", []),
        ("case value in one) atk wi list", []),
        ("unused() { atk wi list", []),
    ],
)
def test_compound_execution_positions(command: str, names: list[str]) -> None:
    """実行され得る条件と本体だけを抽出し、データや不確定な構文を補完しない。"""
    assert [item.segment.tokens[0] for item in extract_bash_invocations(command)] == names


@pytest.mark.parametrize("connection", ["| cat", "|& cat", "> output.log", "2> errors.log", "&"])
def test_compound_inherits_output_connections(connection: str) -> None:
    calls = extract_bash_invocations(f"if test -f marker; then for item in one; do atk wi list; done; fi {connection}")
    inner = [item for item in calls if item.segment.tokens[0] in {"test", "atk"}]
    assert len(inner) == 2
    for item in inner:
        assert item.background == (connection == "&")
        assert item.output_pipe == connection.startswith("|")
        assert item.output_redirected == (connection != "&")


@pytest.mark.parametrize(
    "prefix",
    [
        "time",
        "time -p",
        "time --",
        "time -p --",
        "!",
        "! time -p",
        "! time -p --",
        "time !",
        "! !",
        "time time -p",
        "time -- time -p --",
    ],
)
@pytest.mark.parametrize(
    "body, names",
    [
        ("atk wi list", ["atk"]),
        ("for item in one; do atk wi list; done", ["atk"]),
        ("for ((i=0;i<2;i++)); do atk wi list; done", ["atk"]),
        ("select item in one; do atk wi list; done", ["atk"]),
        ("while test -f marker; do atk wi list; done", ["test", "atk"]),
        ("until test -f marker; do atk wi list; done", ["test", "atk"]),
        ("if test -f marker; then atk wi list; fi", ["test", "atk"]),
        ("case value in one) atk wi list;; esac", ["atk"]),
        ("{ atk wi list; }", ["atk"]),
        ("(atk wi list)", ["atk"]),
        ("unused() { atk wi list; }", []),
        ("for item in one; do ! if test -f marker; then atk wi list; fi; done", ["test", "atk"]),
    ],
)
def test_reserved_pipeline_prefix_preserves_execution_positions(prefix: str, body: str, names: list[str]) -> None:
    calls = extract_bash_invocations(f"{prefix} {body}")
    assert [item.segment.tokens[0] for item in calls] == names
    assert all(item.arguments_known for item in calls)


@pytest.mark.parametrize("prefix", ["time -p", "time --", "time -p --", "! time", "coproc", "coproc WORKER"])
@pytest.mark.parametrize("connection", ["", "| cat", "|& cat", "> output.log", "2> errors.log", "&"])
def test_prefixed_compound_connections(prefix: str, connection: str) -> None:
    """外側の接続とcoprocの暗黙パイプ・非同期を条件と本体へ継承する。"""
    calls = extract_bash_invocations(f"{prefix} if test -f marker; then atk wi list; fi {connection}")
    inner = [item for item in calls if item.segment.tokens[0] in {"test", "atk"}]
    assert len(inner) == 2
    coprocess = prefix.startswith("coproc")
    for item in inner:
        assert item.background == (coprocess or connection == "&")
        assert item.output_pipe == (connection.startswith("|") or coprocess and connection != "> output.log")
        assert item.output_redirected == (coprocess or connection not in {"", "&"})


@pytest.mark.parametrize(
    "command, names",
    [
        ("coproc atk wi list", ["atk"]),
        ("coproc time -p for item in one; do atk wi list; done", ["atk"]),
        ("coproc WORKER { atk wi list; }", ["atk"]),
        ("coproc WORKER (atk wi list)", ["atk"]),
        ("coproc WORKER unused() { atk wi list; }", []),
        ("'time' atk wi list", ["time"]),
        ("\\! atk wi list", ["!"]),
        ("/usr/bin/time atk wi list", ["/usr/bin/time"]),
        ("command time atk wi list", ["time"]),
        ("printf '%s' 'time ! coproc'; atk wi list", ["printf", "atk"]),
        ("time", []),
        ("! if test -f marker; then atk wi list", []),
        ("time for item in one; do $command wi list; done", []),
    ],
)
def test_prefix_names_and_non_prefix_inputs(command: str, names: list[str]) -> None:
    """coprocの任意名と、外部名・引用・引数・不確定な入力を区別する。"""
    assert [item.segment.tokens[0] for item in extract_bash_invocations(command)] == names


@pytest.mark.parametrize("prefix", ["time --", "time -p --"])
def test_time_option_terminator_preserves_arguments(prefix: str) -> None:
    calls = extract_bash_invocations(f"{prefix} git status")
    assert len(calls) == 1
    assert calls[0].segment.tokens == ("git", "status")
    assert calls[0].static_tokens == ("git", "status")
    assert calls[0].arguments_known


@pytest.mark.parametrize(
    "command",
    ["$COMMAND > /fixed/output.md", "> /fixed/output.md", "A=1 > /fixed/output.md"],
    ids=["unknown-command", "redirect-only", "assignment-only"],
)
def test_effects_keep_static_outputs_of_unknown_executions(command: str) -> None:
    """実行するコマンドが未知でも、構文から確定した出力先は実行位置と独立して保持する。"""
    assert not extract_bash_invocations(command)
    effects = extract_bash_effects(command)
    assert [item.execution_known for item in effects] == [False]
    assert effects[0].static_outputs[0] == "/fixed/output.md"


def test_static_shell_body_is_parsed_even_with_unknown_positional_arguments() -> None:
    invocations = extract_bash_invocations("sh -c 'printf x > /fixed/output.md; cat /fixed/input.md' name \"$ARG\"")
    assert [item.segment.tokens[0] for item in invocations] == ["printf", "cat"]
    assert invocations[0].static_outputs[0] == "/fixed/output.md"

    unknown = extract_bash_invocations('sh -c "$BODY"')
    assert [item.segment.tokens[0] for item in unknown] == ["sh"]


@pytest.mark.parametrize(
    "prefix",
    ["bash -co pipefail", "bash -cO extglob", "bash -o pipefail -c", "bash -c -o pipefail", "bash --rcfile data -c"],
)
def test_shell_option_values_preserve_body_and_output_connections(prefix: str) -> None:
    calls = extract_bash_invocations(f"{prefix} 'atk wi list | cat' session_review_evidence.py")
    assert [item.segment.tokens for item in calls] == [("atk", "wi", "list"), ("cat",)]
    assert calls[0].output_pipe
    assert not calls[1].output_redirected
