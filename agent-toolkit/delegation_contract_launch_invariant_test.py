import pathlib

from agent_toolkit._testing.delegation_contract_support import (
    _RETIRED_LAUNCH_DELEGATION,
    _launch_role_errors,
    _parent_body,
    _write_pair,
)


def test_parent_launch_sections_name_subagent_role() -> None:
    errors = _launch_role_errors(pathlib.Path(__file__).resolve().parent)

    assert not errors, "\n".join(errors)


def test_parent_launch_section_without_role_is_reported(tmp_path: pathlib.Path) -> None:
    _write_pair(
        tmp_path,
        parent_body=_parent_body(
            after_marker="\n`task.subagent.md`を指定する起動（共通節" + _RETIRED_LAUNCH_DELEGATION + "）で起動する。\n"
        ),
    )
    assert _launch_role_errors(tmp_path) == [
        "起動を述べる節に役割名が無い: task.parent.md -> task",
        "起動の形を共通節へ委ねている: task.parent.md",
    ]

    _write_pair(tmp_path, parent_body=_parent_body(after_marker="\n`atk agents start --role task`で起動する。\n"))
    assert not _launch_role_errors(tmp_path)
