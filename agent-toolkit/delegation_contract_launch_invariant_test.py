"""委譲契約の主題別不変条件を検証する。"""

import pathlib

from agent_toolkit._testing.delegation_contract_support import (
    _RETIRED_LAUNCH_DELEGATION,
    _launch_role_errors,
    _parent_body,
    _write_pair,
)


def test_parent_launch_sections_name_subagent_role() -> None:
    """配布する全ての`<役割名>.parent.md`が、起動を述べる節で`subagent_md_path`へ渡す役割名を書く。"""
    errors = _launch_role_errors(pathlib.Path(__file__).resolve().parent)

    assert not errors, "\n".join(errors)


def test_parent_launch_section_without_role_is_reported(tmp_path: pathlib.Path) -> None:
    """役割名を書かず共通節へ起動の形を委ねる`<役割名>.parent.md`を報告し、役割名を書いた文書を受理する。"""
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

    _write_pair(tmp_path, parent_body=_parent_body(after_marker="\n| `subagent_md_path` | `task` |\n"))
    assert not _launch_role_errors(tmp_path)
