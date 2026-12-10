import json
import pathlib
from types import SimpleNamespace

import pytest

from agent_toolkit._common import session_registry
from agent_toolkit._hooks import commit_delegate_guard, git_commit_msg

_OWN = "11111111-1111-4111-8111-111111111111"
_CHILD = "22222222-2222-4222-8222-222222222222"
_GRANDCHILD = "33333333-3333-4333-8333-333333333333"
_PARENT = "44444444-4444-4444-8444-444444444444"
_OTHER = "55555555-5555-4555-8555-555555555555"


def _registry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, sessions: dict[str, tuple[str | None, str, bool]]
) -> pathlib.Path:
    """会話ごとに（委譲元、作業場所、稼働中か）を持つ共有状態を作る。  pyfltr: allow-comment"""
    directory = tmp_path / "sessions"
    directory.mkdir()
    for session, (parent, cwd, _running) in sessions.items():
        (directory / f"{session}.json").write_text(json.dumps({"launcher_session_id": parent, "cwd": cwd}), encoding="utf-8")

    def resolve(session: str) -> object:
        _parent, cwd, running = sessions[session]
        state = session_registry.Resolution.RUNNING if running else session_registry.Resolution.TERMINAL
        return SimpleNamespace(
            state=state, resume_info=SimpleNamespace(cwd=cwd, launch_info=SimpleNamespace(label=session[:2]))
        )

    monkeypatch.setattr(session_registry, "registry_directory", lambda: directory)
    monkeypatch.setattr(session_registry, "resolve", resolve)
    return directory


@pytest.mark.parametrize(
    ("sessions", "blocking"),
    [
        pytest.param({_CHILD: (_OWN, "{tree}", True)}, [_CHILD], id="running-child"),
        pytest.param({_CHILD: (_OWN, "{tree}/sub", True)}, [_CHILD], id="child-in-subdirectory"),
        pytest.param(
            {_CHILD: (_OWN, "{tree}", True), _GRANDCHILD: (_CHILD, "{tree}", True)}, [_CHILD, _GRANDCHILD], id="descendants"
        ),
        pytest.param({_OWN: (_PARENT, "{tree}", True), _PARENT: (None, "{tree}", True)}, [], id="own-and-ancestor"),
        pytest.param({_CHILD: (_OWN, "{other}", True)}, [], id="other-worktree"),
        pytest.param({_CHILD: (_OWN, "{tree}/nested/sub", True)}, [], id="nested-worktree"),
        pytest.param({_CHILD: (_OWN, "{tree}", False)}, [], id="finished-child"),
    ],
)
def test_blocks_only_running_descendants_in_the_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, sessions: dict, blocking: list[str]
) -> None:
    tree, other = tmp_path / "tree", tmp_path / "other"
    (tree / "sub").mkdir(parents=True)
    (tree / "nested" / "sub").mkdir(parents=True)
    (tree / "nested" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    other.mkdir()
    _registry(
        tmp_path,
        monkeypatch,
        {key: (parent, cwd.format(tree=tree, other=other), running) for key, (parent, cwd, running) in sessions.items()},
    )
    finding = commit_delegate_guard.inspect(tree, {"CLAUDE_CODE_SESSION_ID": _OWN})
    assert sorted(session for session, _label in finding.blocking) == sorted(blocking)
    assert finding.warning is None


def test_warns_when_own_conversation_is_not_in_shared_state(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(tmp_path, monkeypatch, {_OTHER: (None, str(tmp_path), True)})
    finding = commit_delegate_guard.inspect(tmp_path, {"CLAUDE_CODE_SESSION_ID": _OWN})
    assert not finding.blocking
    assert finding.warning is not None and _OWN in finding.warning and _OTHER in finding.warning


def test_unrelated_conversation_of_a_registered_caller_neither_blocks_nor_warns(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path, monkeypatch, {_OWN: (None, str(tmp_path), True), _OTHER: (None, str(tmp_path), True)})
    finding = commit_delegate_guard.inspect(tmp_path, {"CLAUDE_CODE_SESSION_ID": _OWN})
    assert finding == commit_delegate_guard.Finding()


@pytest.mark.parametrize("with_child", [True, False])
def test_warns_about_unreadable_entries(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, with_child: bool) -> None:
    sessions: dict[str, tuple[str | None, str, bool]] = {_OTHER: (None, str(tmp_path), True)}
    if with_child:
        sessions[_CHILD] = (_OWN, str(tmp_path), True)
    _registry(tmp_path, monkeypatch, sessions)
    readable = session_registry.resolve

    def resolve(session: str) -> object:
        if session == _OTHER:
            return SimpleNamespace(state=session_registry.Resolution.UNREADABLE, resume_info=None)
        return readable(session)

    monkeypatch.setattr(session_registry, "resolve", resolve)
    finding = commit_delegate_guard.inspect(tmp_path, {"CLAUDE_CODE_SESSION_ID": _OWN})
    assert [session for session, _label in finding.blocking] == ([_CHILD] if with_child else [])
    assert finding.warning is not None and _OTHER in finding.warning and "一部を読めない" in finding.warning


def test_warns_without_conversation_identity(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(tmp_path, monkeypatch, {_CHILD: (_OWN, str(tmp_path), True)})
    finding = commit_delegate_guard.inspect(tmp_path, {})
    assert not finding.blocking
    assert finding.warning is not None and _CHILD in finding.warning


def test_warns_when_shared_state_is_unreadable(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable() -> pathlib.Path:
        raise PermissionError("拒否")

    monkeypatch.setattr(session_registry, "registry_directory", unreadable)
    finding = commit_delegate_guard.inspect(tmp_path, {"CODEX_THREAD_ID": _OWN})
    assert not finding.blocking
    assert finding.warning is not None and "共有状態を読めない" in finding.warning


@pytest.mark.parametrize("blocked", [True, False])
def test_pre_commit_stops_before_existing_hooks(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], blocked: bool
) -> None:
    """既存hook（prekの退避）へ転送する前に止め、止めない時は今までどおり転送する。  pyfltr: allow-comment"""
    forwarded: list[str] = []
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _OWN)
    monkeypatch.setattr(git_commit_msg, "has_agent_commit_context", lambda: True)
    monkeypatch.setattr(git_commit_msg, "_git_text", lambda _original, *_arguments: f"{tmp_path}\n")
    monkeypatch.setattr(git_commit_msg, "_forward_existing", lambda name, *_args, **_kwargs: forwarded.append(name) or 0)
    finding = commit_delegate_guard.Finding(blocking=((_CHILD, "lane-03-impl"),) if blocked else ())
    monkeypatch.setattr(commit_delegate_guard, "inspect", lambda _worktree, _environment: finding)
    status = git_commit_msg.run_hook("pre-commit", [], tmp_path)
    assert (status, forwarded) == ((1, []) if blocked else (0, ["pre-commit"]))
    error = capsys.readouterr().err
    if blocked:
        assert _CHILD in error and "lane-03-impl" in error
        assert "atk agents wait" in error and "作業ツリーの保護" in error


@pytest.mark.parametrize(
    ("own_record", "warns"),
    [
        pytest.param("missing", True, id="own-missing"),
        pytest.param("unreadable", True, id="own-unreadable"),
        pytest.param("readable", False, id="own-readable"),
    ],
)
def test_own_record_must_be_readable_to_clear_unrelated_conversations(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, own_record: str, warns: bool
) -> None:
    """自会話の記録は存在だけでなく読めた時だけ、同じ作業ツリーの他の稼働中の会話を無関係と判定する。  pyfltr: allow-comment"""
    sessions: dict[str, tuple[str | None, str, bool]] = {_OTHER: (None, str(tmp_path), True)}
    if own_record != "missing":
        sessions[_OWN] = (None, str(tmp_path), True)
    _registry(tmp_path, monkeypatch, sessions)
    readable = session_registry.resolve

    def resolve(session: str) -> object:
        if session == _OWN and own_record == "unreadable":
            return SimpleNamespace(state=session_registry.Resolution.UNREADABLE, resume_info=None)
        return readable(session)

    monkeypatch.setattr(session_registry, "resolve", resolve)
    finding = commit_delegate_guard.inspect(tmp_path, {"CLAUDE_CODE_SESSION_ID": _OWN})
    assert not finding.blocking
    if warns:
        assert finding.warning is not None and _OWN in finding.warning and _OTHER in finding.warning
    else:
        assert finding.warning is None
