"""担当の起動準備で`<役割名>.subagent.md`の本文を読む操作への案内の試験。"""

import pathlib
from types import SimpleNamespace

import pytest

from agent_toolkit._common.delegated_session import DELEGATED_SESSION_ENV
from agent_toolkit._hooks.pretooluse import role_definition_reads
from agent_toolkit._testing.pretooluse_support import _additional_context, _run


@pytest.fixture(name="roles")
def _roles(tmp_path: pathlib.Path) -> pathlib.Path:
    directory = tmp_path / "plugin" / "skills" / "delegate" / "roles"
    directory.mkdir(parents=True)
    for name in ("exec-review.subagent.md", "exec-review.parent.md"):
        (directory / name).write_text("本文\n", encoding="utf-8")
    return directory


@pytest.mark.parametrize(
    ("tool_name", "make_input", "warned"),
    [
        ("Read", lambda path: {"file_path": str(path)}, True),
        ("Bash", lambda path: {"command": f"cat {path}"}, True),
        ("Bash", lambda path: {"command": f"sed -n 1,20p {path}"}, True),
        ("Bash", lambda path: {"command": f"head -5 {path}"}, True),
        ("Bash", lambda path: {"command": f"wc -l {path}"}, False),
        ("Bash", lambda path: {"command": f"ls {path.parent}"}, False),
        ("Bash", lambda path: {"command": f"grep -c 本文 {path}"}, False),
        ("Read", lambda path: {"file_path": str(path.with_name("exec-review.parent.md"))}, False),
    ],
)
def test_reading_subagent_definition_points_to_parent_document(roles: pathlib.Path, tool_name, make_input, warned) -> None:
    document = roles / "exec-review.subagent.md"
    payload = {"tool_name": tool_name, "tool_input": make_input(document), "cwd": str(roles)}

    context = _additional_context(_run(payload))

    assert ("起動の準備では`exec-review.subagent.md`を読まない" in context) is warned
    assert (str(roles / "exec-review.parent.md") in context) is warned


@pytest.mark.parametrize(("task_role", "warned"), [("exec-review", False), ("implement", True)])
def test_the_launched_role_may_reread_its_own_definition(
    roles: pathlib.Path, monkeypatch: pytest.MonkeyPatch, task_role: str, warned: bool
) -> None:
    monkeypatch.setenv(DELEGATED_SESSION_ENV, "1")
    info = SimpleNamespace(launch_info=SimpleNamespace(task_role=task_role))
    monkeypatch.setattr(
        role_definition_reads.session_registry,
        "resolve",
        lambda _sid: SimpleNamespace(resume_info=info, handoff_info=None),
    )
    document = roles / "exec-review.subagent.md"

    notice = role_definition_reads.subagent_definition_read_notice("Read", {"file_path": str(document)}, str(roles), "sid")

    assert (notice is not None and "exec-review.parent.md" in notice) is warned
