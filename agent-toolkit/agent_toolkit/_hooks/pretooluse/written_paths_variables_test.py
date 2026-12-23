"""書込先の表記と代入の作用範囲による判定の差を検出する。"""

import pathlib

import pytest

from agent_toolkit._common import write_targets


def _resolved_writes(command: str) -> list[str]:
    return [
        str(pathlib.Path(p).resolve())
        for p in write_targets.bash_write_paths(command, "")
        if p and not write_targets.is_discard_path(pathlib.Path(p))
    ]


@pytest.mark.parametrize("suffix", ["setup.sh", "note.md", "app.py"])
@pytest.mark.parametrize("reference", ["$T", "${T}"])
@pytest.mark.parametrize(
    "command",
    ["cat > {path} <<'EOF'\n本文\nEOF\n", "tee {path} <<'EOF'\n本文\nEOF\n", "sed -i 's/a/b/' {path}"],
)
def test_variable_write_matches_literal(tmp_path: pathlib.Path, suffix: str, reference: str, command: str) -> None:
    """表記と一時領域かどうかによらず、確定した書込先を返す。  pyfltr: allow-comment"""
    temporary = tmp_path / "managed-temp"
    directory = tmp_path / "repo" if suffix == "app.py" else temporary / "session-test"
    directory.mkdir(parents=True)
    target = directory / suffix
    target.write_text("a", encoding="utf-8")
    literal_cmd = command.format(path=str(target))
    variable_cmd = f"T={directory}; " + command.format(path=f"{reference}/{suffix}")
    assert _resolved_writes(variable_cmd) == [str(target)]
    assert _resolved_writes(variable_cmd) == _resolved_writes(literal_cmd)


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "T=$(pwd); ",
        "T=$UNSET; ",
        "T=/repo cat /dev/null; ",
        "(T=/repo); ",
        "false || T=/repo; ",
        "if true; then T=/repo; fi; ",
        "T=/repo | cat; ",
    ],
)
def test_unresolved_assignment_is_not_a_known_path(prefix: str) -> None:
    assert not _resolved_writes(prefix + "cat > $T/app.py <<'EOF'\nx\nEOF\n")


@pytest.mark.parametrize("condition", ["[ -f a ]", "[[ -f a ]]", "[[ $x =~ ^(a|b)$ ]]", "[[ a > b ]]"])
def test_relative_write_after_condition_is_known(tmp_path: pathlib.Path, condition: str) -> None:
    target = str((tmp_path / "out.md").resolve())
    assert write_targets.bash_write_paths(f"{condition} && echo x > out.md", str(tmp_path)) == [target]
