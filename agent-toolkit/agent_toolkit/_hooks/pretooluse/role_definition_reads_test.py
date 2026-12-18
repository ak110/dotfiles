import pathlib
import subprocess
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import managed_temp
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


def _launched(
    monkeypatch: pytest.MonkeyPatch, task_role: str | None, prompt: str = "", followups: tuple[str, ...] = ()
) -> None:
    monkeypatch.setenv(DELEGATED_SESSION_ENV, "1")
    launch = SimpleNamespace(task_role=task_role, prompt=prompt, followup_prompts=followups)
    info = SimpleNamespace(launch_info=launch)
    monkeypatch.setattr(
        role_definition_reads.session_registry,
        "resolve",
        lambda _sid: SimpleNamespace(resume_info=info, handoff_info=None),
    )


def _notice(document: pathlib.Path, tool_name: str = "Read") -> str | None:
    tool_input = {"file_path": str(document)} if tool_name == "Read" else {"command": f"cat {document}"}
    return role_definition_reads.subagent_definition_read_notice(tool_name, tool_input, str(document.parent), "sid", {})


@pytest.mark.parametrize(
    ("task_role", "read", "warned"),
    [
        ("exec-review.subagent.md", "exec-review", False),
        ("exec-review", "exec-review", False),
        ("exec-review.subagent.md", "implement", True),
        ("implement.subagent.md", "exec-review", True),
    ],
)
def test_the_launched_role_may_reread_its_own_definition(
    roles: pathlib.Path, monkeypatch: pytest.MonkeyPatch, task_role: str, read: str, warned: bool
) -> None:
    (roles / "implement.subagent.md").write_text("本文\n", encoding="utf-8")
    _launched(monkeypatch, task_role)

    notice = _notice(roles / f"{read}.subagent.md")

    assert (notice is not None and f"`{read}.subagent.md`を読まない" in notice) is warned


@pytest.mark.parametrize("tool_name", ["Read", "Bash"])
@pytest.mark.parametrize(
    ("read", "in_followup", "warned"),
    [("wi-draft-review", False, False), ("wi-draft-review", True, False), ("implement", False, True)],
)
def test_freeform_delegate_may_read_the_role_named_in_its_request(
    roles: pathlib.Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, read: str, in_followup: bool, warned: bool
) -> None:
    for name in ("wi-draft-review.subagent.md", "implement.subagent.md"):
        (roles / name).write_text("本文\n", encoding="utf-8")
    request = f"次の役割文書の手順を全文読んで実行せよ: {roles / 'wi-draft-review.subagent.md'}"
    _launched(monkeypatch, None, "" if in_followup else request, (request,) if in_followup else ())

    notice = _notice(roles / f"{read}.subagent.md", tool_name)

    assert (notice is not None and f"`{read}.subagent.md`を読まない" in notice) is warned


def test_delegate_without_role_or_request_is_warned(roles: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _launched(monkeypatch, None, "調査せよ")

    assert _notice(roles / "exec-review.subagent.md") is not None


@pytest.mark.parametrize(("parent", "mentioned"), [(True, True), (False, False)])
def test_notice_names_parent_document_only_when_it_exists(roles: pathlib.Path, parent: bool, mentioned: bool) -> None:
    role = "add-wi" if parent else "defect-investigation"
    (roles / f"{role}.subagent.md").write_text("本文\n", encoding="utf-8")
    if parent:
        (roles / f"{role}.parent.md").write_text("本文\n", encoding="utf-8")

    notice = _notice(roles / f"{role}.subagent.md")

    assert notice is not None
    assert (str(roles / f"{role}.parent.md") in notice) is mentioned
    assert ".parent.md" in notice if mentioned else ".parent.md" not in notice
    assert "atk run-script delegation-prompt -- --kind inputs <役割名>" in notice


def _git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)  # noqa: S607


@pytest.fixture(name="repository")
def _repository(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "repo"
    tracked = root / "agent-toolkit" / "skills" / "delegate" / "roles"
    released = root / ".local-plugin-marketplace" / "releases" / "0123" / "agent-toolkit" / "skills" / "delegate" / "roles"
    for directory in (tracked, released):
        directory.mkdir(parents=True)
        for name in ("exec-review.subagent.md", "exec-review.parent.md"):
            (directory / name).write_text("本文\n", encoding="utf-8")
    (root / ".gitignore").write_text(".local-plugin-marketplace/\n", encoding="utf-8")
    _git("init", "-q", str(root))
    _git("-C", str(root), "add", ".gitignore", "agent-toolkit")
    return root


@pytest.mark.parametrize(
    ("relative", "warned"),
    [
        ("agent-toolkit/skills/delegate/roles", False),
        (".local-plugin-marketplace/releases/0123/agent-toolkit/skills/delegate/roles", True),
    ],
)
@pytest.mark.parametrize("tool_name", ["Read", "Bash"])
@pytest.mark.parametrize("name", ["exec-review", "newrole"])
def test_reading_git_tracked_role_document_is_not_warned(
    repository: pathlib.Path, relative: str, warned: bool, tool_name: str, name: str
) -> None:
    document = repository / relative / f"{name}.subagent.md"
    if name == "newrole":
        document.write_text("作成中\n", encoding="utf-8")
    tool_input = {"file_path": str(document)} if tool_name == "Read" else {"command": f"cat {document}"}
    payload = {"tool_name": tool_name, "tool_input": tool_input, "cwd": str(repository)}

    context = _additional_context(_run(payload))

    assert (f"起動の準備では`{name}.subagent.md`を読まない" in context) is warned


def test_role_document_outside_git_is_warned(roles: pathlib.Path) -> None:
    (roles / "newrole.subagent.md").write_text("作成中\n", encoding="utf-8")

    notice = _notice(roles / "newrole.subagent.md")

    assert notice is not None and "newrole.parent.md" not in notice


@pytest.mark.parametrize(("agent_id", "warned"), [("a1b2c3", False), (None, True)])
@pytest.mark.parametrize("tool_name", ["Read", "Bash"])
def test_subagent_reading_role_document_is_not_warned(
    roles: pathlib.Path, agent_id: str | None, warned: bool, tool_name: str
) -> None:
    document = roles / "exec-review.subagent.md"
    tool_input = {"file_path": str(document)} if tool_name == "Read" else {"command": f"cat {document}"}
    payload = {"tool_name": tool_name, "tool_input": tool_input, "cwd": str(roles)}
    if agent_id is not None:
        payload["agent_id"] = agent_id

    context = _additional_context(_run(payload))

    assert ("起動の準備では`exec-review.subagent.md`を読まない" in context) is warned


@pytest.mark.parametrize(
    ("prefix", "kind", "warned"),
    [
        ("reader-materials", "head", False),
        ("reader-materials", "base", False),
        ("reader-materials", "diff", False),
        ("other-work", "head", True),
    ],
)
def test_reading_saved_reader_material_is_not_warned(prefix: str, kind: str, warned: bool) -> None:
    directory = managed_temp.create_managed_temp(prefix)
    roles = directory / "0" / kind / "agent-toolkit" / "skills" / "delegate" / "roles"
    roles.mkdir(parents=True)
    document = roles / "exec-review.subagent.md"
    document.write_text("本文\n", encoding="utf-8")
    payload = {"tool_name": "Read", "tool_input": {"file_path": str(document)}, "cwd": str(directory)}

    context = _additional_context(_run(payload))

    assert ("起動の準備では`exec-review.subagent.md`を読まない" in context) is warned
