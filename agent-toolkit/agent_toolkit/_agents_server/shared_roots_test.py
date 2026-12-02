"""`_agents_server/shared_roots.py`の振る舞いを検証する。"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._agents_server import (
    shared_layout,
    shared_roots,
    shared_sweep,
)


def test_process_root_identities_are_valid_and_collision_free() -> None:
    first = shared_roots.create_process_root_identity()
    second = shared_roots.create_process_root_identity()

    assert first.file_name == "root.json"
    assert first.host_session_id is None
    assert shared_layout.valid_session_id(first.root_session_id)
    assert first.root_session_id != second.root_session_id


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({"AGENT_TOOLKIT_OWNER_SESSION": "owner"}, "owner"),
        ({"CLAUDE_CODE_SESSION_ID": "root-session"}, "root-session"),
        ({}, None),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "../invalid"}, None),
    ],
)
def test_resolve_root_session_id(environment: dict[str, str], expected: str | None) -> None:
    assert shared_roots.resolve_root_session_id(environment) == expected


def test_conversation_root_resolution_uses_only_alias_with_existing_target(tmp_path: pathlib.Path) -> None:
    """索引の有無、妥当性および参照先の実在を別々の解決状態として返す。"""
    environment = {"CLAUDE_CODE_SESSION_ID": "current-session"}
    resolution = shared_roots.resolve_conversation_root(environment, tmp_path)
    assert resolution == shared_roots.ConversationRootResolution(
        current_session_id="current-session",
        root_session_id="current-session",
        alias_present=False,
        alias_valid=False,
        mapping_confirmed=False,
    )

    aliases = shared_layout.aliases_directory(tmp_path)
    aliases.mkdir(parents=True)
    alias_path = aliases / "current-session.json"
    alias_path.write_text(json.dumps({"version": 1, "root_session_id": "root-session"}), encoding="utf-8")
    resolution = shared_roots.resolve_conversation_root(environment, tmp_path)
    assert resolution is not None
    assert resolution.root_session_id == "current-session"
    assert resolution.alias_present is True
    assert resolution.alias_valid is True
    assert resolution.mapping_confirmed is False

    shared_layout.status_directory("root-session", tmp_path).mkdir()
    resolution = shared_roots.resolve_conversation_root(environment, tmp_path)
    assert resolution is not None
    assert resolution.root_session_id == "root-session"
    assert resolution.mapping_confirmed is True


def test_conversation_root_resolution_confirms_direct_root_directory(tmp_path: pathlib.Path) -> None:
    environment = {"CLAUDE_CODE_SESSION_ID": "root-session"}
    shared_layout.status_directory("root-session", tmp_path).mkdir(parents=True)

    resolution = shared_roots.resolve_conversation_root(environment, tmp_path)

    assert resolution is not None
    assert resolution.root_session_id == "root-session"
    assert resolution.alias_present is False
    assert resolution.mapping_confirmed is True


def test_wait_identity_uses_explicit_existing_root_without_environment(tmp_path: pathlib.Path) -> None:
    shared_layout.status_directory("mcp-root", tmp_path).mkdir(parents=True)

    identity = shared_roots.resolve_wait_identity({}, "mcp-root", tmp_path)

    assert identity == shared_roots.StatusFileIdentity("mcp-root", "root.json", None)


@pytest.mark.parametrize("root_session_id", ["../invalid", "missing-root"])
def test_wait_identity_rejects_invalid_or_missing_explicit_root(
    tmp_path: pathlib.Path,
    root_session_id: str,
) -> None:
    """不正な形式と実在しない明示ルートを待機対象として受理しない。"""
    with pytest.raises(ValueError):
        shared_roots.resolve_wait_identity({}, root_session_id, tmp_path)


def test_wait_identity_rejects_explicit_root_different_from_confirmed_conversation(
    tmp_path: pathlib.Path,
) -> None:
    shared_layout.status_directory("conversation-root", tmp_path).mkdir(parents=True)
    shared_layout.status_directory("other-root", tmp_path).mkdir(parents=True)

    with pytest.raises(ValueError, match="一致しません"):
        shared_roots.resolve_wait_identity(
            {"CLAUDE_CODE_SESSION_ID": "conversation-root"},
            "other-root",
            tmp_path,
        )


def test_nested_codex_wait_uses_writer_confirmed_under_its_own_root(tmp_path: pathlib.Path) -> None:
    env = {"AGENT_TOOLKIT_OWNER_SESSION": "old-root", "CODEX_THREAD_ID": "current-thread"}
    for root in ("old-root", "next-root"):
        shared_layout.status_directory(root, tmp_path).mkdir(parents=True)
    shared_roots.write_root_alias("current-thread", "next-root", tmp_path)
    shared_roots.write_host_alias("old-root", "old-writer", "current-thread", tmp_path)

    assert shared_roots.resolve_wait_identity(env, None, tmp_path) == shared_roots.StatusFileIdentity(
        "old-root", "old-writer.json", "old-writer"
    )
    shared_roots.write_host_alias("next-root", "next-writer", "current-thread", tmp_path)
    assert shared_roots.resolve_wait_identity(env, None, tmp_path) == shared_roots.StatusFileIdentity(
        "next-root", "next-writer.json", "next-writer"
    )
    assert shared_roots.resolve_conversation_root_session_id(env, tmp_path) == "old-root"


@pytest.mark.parametrize("alias", ["current-conversation", "loop-conversation", None])
def test_process_loop_claude_wait_uses_current_conversation_not_old_alias(tmp_path: pathlib.Path, alias: str | None) -> None:
    environment = {
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "loop-conversation",
        "CLAUDE_CODE_SESSION_ID": "current-conversation",
    }
    for root in ("current-conversation", "loop-conversation"):
        shared_layout.status_directory(root, tmp_path).mkdir(parents=True)
    if alias is not None:
        shared_roots.write_root_alias("current-conversation", alias, tmp_path)
    expected = shared_roots.StatusFileIdentity("current-conversation", "root.json", None)
    assert shared_roots.resolve_wait_identity(environment, None, tmp_path) == expected
    assert shared_roots.resolve_wait_identity(environment, "current-conversation", tmp_path) == expected
    with pytest.raises(ValueError, match="一致しません"):
        shared_roots.resolve_wait_identity(environment, "loop-conversation", tmp_path)


@pytest.mark.parametrize("claude", [False, True], ids=["unidentified-host", "claude"])
def test_process_loop_wait_without_host_conversation_uses_host_marker(tmp_path: pathlib.Path, claude: bool) -> None:
    environment = {
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "loop-conversation",
    }
    if claude:
        environment["CLAUDECODE"] = "1"
    for root in ("current-conversation", "loop-conversation"):
        shared_layout.status_directory(root, tmp_path).mkdir(parents=True)
    shared_roots.write_root_alias("current-conversation", "current-conversation", tmp_path)
    if claude:
        for root in (None, "current-conversation", "loop-conversation"):
            with pytest.raises(ValueError, match="現在のClaude Code会話IDを確認できません"):
                shared_roots.resolve_wait_identity(environment, root, tmp_path)
    else:
        assert shared_roots.resolve_wait_identity(environment, None, tmp_path) == shared_roots.StatusFileIdentity(
            "loop-conversation", "root.json", None
        )


def test_process_loop_claude_wait_requires_writer_proof_for_a_different_root(tmp_path: pathlib.Path) -> None:
    environment = {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1", "CLAUDE_CODE_SESSION_ID": "current-conversation"}
    shared_layout.status_directory("other-root", tmp_path).mkdir(parents=True)
    shared_roots.write_root_alias("current-conversation", "other-root", tmp_path)
    with pytest.raises(ValueError, match="書込主体を確認できません"):
        shared_roots.resolve_wait_identity(environment, None, tmp_path)
    shared_roots.write_host_alias("other-root", "writer", "current-conversation", tmp_path)
    shared_layout.status_directory("current-conversation", tmp_path).mkdir()
    assert shared_roots.resolve_wait_identity(environment, None, tmp_path) == shared_roots.StatusFileIdentity(
        "other-root", "writer.json", "writer"
    )


def test_conversation_root_resolution_rejects_invalid_alias(tmp_path: pathlib.Path) -> None:
    environment = {"CLAUDE_CODE_SESSION_ID": "current-session"}
    aliases = shared_layout.aliases_directory(tmp_path)
    aliases.mkdir(parents=True)
    (aliases / "current-session.json").write_text("{}", encoding="utf-8")

    resolution = shared_roots.resolve_conversation_root(environment, tmp_path)

    assert resolution is not None
    assert resolution.root_session_id == "current-session"
    assert resolution.alias_present is True
    assert resolution.alias_valid is False
    assert resolution.mapping_confirmed is False


@pytest.mark.parametrize(
    ("alias_text", "alias_valid"),
    [
        ("{", False),
        ("{}", False),
        (json.dumps({"version": 1, "root_session_id": "missing-root"}), True),
    ],
)
def test_conversation_root_resolution_confirms_direct_root_after_alias_failure(
    tmp_path: pathlib.Path, alias_text: str, alias_valid: bool
) -> None:
    environment = {"CLAUDE_CODE_SESSION_ID": "current-session"}
    shared_layout.status_directory("current-session", tmp_path).mkdir(parents=True)
    aliases = shared_layout.aliases_directory(tmp_path)
    aliases.mkdir(parents=True)
    (aliases / "current-session.json").write_text(alias_text, encoding="utf-8")

    resolution = shared_roots.resolve_conversation_root(environment, tmp_path)

    assert resolution == shared_roots.ConversationRootResolution(
        current_session_id="current-session",
        root_session_id="current-session",
        alias_present=True,
        alias_valid=alias_valid,
        mapping_confirmed=True,
    )


def test_dangling_aliases_are_collected_by_the_expiry_sweep_not_by_each_write(tmp_path: pathlib.Path) -> None:
    """ツール呼び出しごとの索引の書込は自分の索引だけを書き、参照先を失った索引は期限の掃引で回収する。"""
    shared_layout.status_directory("root-session", tmp_path).mkdir(parents=True)
    aliases = shared_layout.aliases_directory(tmp_path)
    aliases.mkdir()
    stale = aliases / "stale-session.json"
    stale.write_text(json.dumps({"version": 1, "root_session_id": "missing-root"}), encoding="utf-8")

    shared_roots.write_root_alias("current-session", "root-session", tmp_path)

    assert json.loads((aliases / "current-session.json").read_text(encoding="utf-8")) == {
        "version": 1,
        "root_session_id": "root-session",
    }
    assert stale.exists()
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path)
    assert not stale.exists()
    assert (aliases / "current-session.json").exists()


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        (
            {"CLAUDE_CODE_SESSION_ID": "root-session"},
            shared_roots.StatusFileIdentity("root-session", "root.json", None),
        ),
        (
            {
                "AGENT_TOOLKIT_OWNER_SESSION": "owner",
                "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
                "CLAUDE_CODE_SESSION_ID": "claude-child",
                "CODEX_THREAD_ID": "ignored-codex-child",
            },
            shared_roots.StatusFileIdentity("owner", "claude-child.json", "claude-child"),
        ),
        (
            {
                "AGENT_TOOLKIT_OWNER_SESSION": "owner",
                "CLAUDE_CODE_SESSION_ID": "root-session",
                "CODEX_THREAD_ID": "codex-child",
            },
            shared_roots.StatusFileIdentity("owner", "codex-child.json", "codex-child"),
        ),
        (
            {
                "AGENT_TOOLKIT_OWNER_SESSION": "owner",
                "AGENT_TOOLKIT_STATUS_HOST_SESSION": "writer-session",
            },
            shared_roots.StatusFileIdentity("owner", "writer-session.json", "writer-session"),
        ),
        ({}, None),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "owner"}, None),
        ({"CLAUDE_CODE_SESSION_ID": "../invalid"}, None),
        (
            {
                "AGENT_TOOLKIT_OWNER_SESSION": "owner",
                "CODEX_THREAD_ID": "invalid/child",
            },
            None,
        ),
    ],
)
def test_resolve_status_file_identity(environment: dict[str, str], expected: shared_roots.StatusFileIdentity | None) -> None:
    assert shared_roots.resolve_status_file_identity(environment) == expected


def test_write_host_alias_resolves_writer_to_thread_id(tmp_path: pathlib.Path) -> None:
    shared_roots.write_host_alias("root", "writer", "thread", tmp_path)

    assert json.loads((shared_layout.hosts_directory("root", tmp_path) / "writer.json").read_text(encoding="utf-8")) == {
        "version": 1,
        "host_session_id": "thread",
    }
    with pytest.raises(ValueError, match="invalid session_id"):
        shared_roots.write_host_alias("root", "bad/writer", "thread", tmp_path)


def test_resolve_status_owner_identity_uses_writer_alias(tmp_path: pathlib.Path) -> None:
    """Codex threadを内側MCPの書込主体へ逆引きする。"""
    environment = {"AGENT_TOOLKIT_OWNER_SESSION": "root", "CODEX_THREAD_ID": "thread"}
    shared_roots.write_host_alias("root", "writer", "thread", tmp_path)

    assert shared_roots.resolve_status_owner_identity(environment, tmp_path) == shared_roots.StatusFileIdentity(
        "root", "writer.json", "writer"
    )


def test_resolve_status_owner_identity_keeps_unindexed_identity(tmp_path: pathlib.Path) -> None:
    environment = {"AGENT_TOOLKIT_OWNER_SESSION": "root", "CODEX_THREAD_ID": "thread"}

    assert shared_roots.resolve_status_owner_identity(environment, tmp_path) == shared_roots.StatusFileIdentity(
        "root", "thread.json", "thread"
    )


def test_resolve_status_owner_identity_recovers_from_live_status_file(tmp_path: pathlib.Path) -> None:
    root = shared_layout.status_directory("root", tmp_path)
    root.mkdir(parents=True)
    (root / "writer.json").write_text('{"version": 1, "host_session_id": "thread", "sessions": []}', encoding="utf-8")

    assert shared_roots.resolve_status_owner_identity(
        {"AGENT_TOOLKIT_OWNER_SESSION": "root", "CODEX_THREAD_ID": "thread"}, tmp_path
    ) == shared_roots.StatusFileIdentity("root", "writer.json", "writer")


def test_resolve_status_owner_identity_rejects_ambiguous_aliases(tmp_path: pathlib.Path) -> None:
    environment = {"AGENT_TOOLKIT_OWNER_SESSION": "root", "CODEX_THREAD_ID": "thread"}
    shared_roots.write_host_alias("root", "writer-a", "thread", tmp_path)
    shared_roots.write_host_alias("root", "writer-b", "thread", tmp_path)

    with pytest.raises(ValueError, match="書込主体を一意に解決できません"):
        shared_roots.resolve_status_owner_identity(environment, tmp_path)


def test_resolve_status_owner_identity_rejects_two_current_writers(tmp_path: pathlib.Path) -> None:
    root = shared_layout.status_directory("root", tmp_path)
    root.mkdir(parents=True)
    for writer in ("writer-a", "writer-b"):
        shared_roots.write_host_alias("root", writer, "thread", tmp_path)
        (root / f"{writer}.json").write_text(
            json.dumps({"version": 1, "host_session_id": "thread", "sessions": []}), encoding="utf-8"
        )
    with pytest.raises(ValueError, match="書込主体を一意に解決できません"):
        shared_roots.resolve_status_owner_identity(
            {"AGENT_TOOLKIT_OWNER_SESSION": "root", "CODEX_THREAD_ID": "thread"}, tmp_path
        )
