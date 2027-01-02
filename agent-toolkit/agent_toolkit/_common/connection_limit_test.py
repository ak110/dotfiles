import pathlib

import pytest

from agent_toolkit._common import atomic_file, connection_limit, mcp_environment, runtime_environment


def test_connection_limit_survives_reconnect_without_leaking_to_another_conversation(tmp_path: pathlib.Path) -> None:
    chosen = {connection_limit.ENV: "claude:payg"}
    assert connection_limit.ENV in mcp_environment.environment_variable_names(())
    assert connection_limit.bind_session("origin", chosen, tmp_path) == chosen
    assert connection_limit.bind_session("origin", {}, tmp_path) == chosen
    assert connection_limit.bind_session("unrelated", {}, tmp_path) == {}
    with pytest.raises(ValueError, match="固定"):
        connection_limit.bind_session("origin", {connection_limit.ENV: "codex:subscription"}, tmp_path)
    with runtime_environment.bind(runtime_environment.CallerContext({}, tmp_path)):
        with pytest.raises(ValueError, match="固定"):
            connection_limit.require_session_scope("origin", tmp_path)
        connection_limit.require_session_scope("unrelated", tmp_path)
    with runtime_environment.bind(runtime_environment.CallerContext(chosen, tmp_path)):
        connection_limit.require_session_scope("origin", tmp_path)


_RESET = "AGENT_TOOLKIT_CONFIG_CODEX_AUTO_RESET"


def test_the_kept_reset_credit_returns_after_the_environment_is_lost(tmp_path: pathlib.Path) -> None:
    chosen = connection_limit.subscription_only("codex", {})
    assert chosen[_RESET] == "false"
    assert chosen[connection_limit.NO_PAYG_ENV] == "1"
    assert connection_limit.NO_PAYG_ENV in mcp_environment.environment_variable_names(())
    assert connection_limit.bind_session("surplus", chosen, tmp_path) == chosen
    assert connection_limit.bind_session("surplus", {}, tmp_path) == chosen
    assert connection_limit.bind_session("surplus", {_RESET: "true"}, tmp_path) == chosen
    fixed = {connection_limit.ENV: "codex:subscription"}
    assert connection_limit.bind_session("surplus", fixed, tmp_path) == chosen


def test_a_conversation_fixed_without_the_reset_option_is_unchanged(tmp_path: pathlib.Path) -> None:
    fixed = {connection_limit.ENV: "codex:subscription"}
    assert connection_limit.bind_session("plain", fixed, tmp_path) == fixed
    assert connection_limit.bind_session("plain", {}, tmp_path) == fixed
    assert connection_limit.bind_session("plain", {_RESET: "true"}, tmp_path) == fixed | {_RESET: "true"}


def test_the_registration_stays_readable_by_and_from_the_previous_version(tmp_path: pathlib.Path) -> None:
    connection_limit.bind_session("surplus", connection_limit.subscription_only("codex", {}), tmp_path)
    [saved] = tmp_path.rglob("surplus.txt")
    assert saved.read_text(encoding="utf-8") == "codex:subscription"
    (saved.parent / "old.txt").write_text("codex:subscription", encoding="utf-8")
    assert connection_limit.bind_session("old", {}, tmp_path) == {connection_limit.ENV: "codex:subscription"}


def test_an_interrupted_registration_never_leaves_the_connection_without_the_reset_option(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = atomic_file.atomic_write
    written: list[pathlib.Path] = []

    def stop_after_first(path: pathlib.Path, text: str) -> None:
        if written:
            raise KeyboardInterrupt
        written.append(path)
        write(path, text)

    chosen = connection_limit.subscription_only("codex", {})
    with monkeypatch.context() as interrupted:
        interrupted.setattr(atomic_file, "atomic_write", stop_after_first)
        with pytest.raises(KeyboardInterrupt):
            connection_limit.bind_session("surplus", chosen, tmp_path)
    assert connection_limit.bind_session("surplus", {}, tmp_path) == {}, "接続だけの登録は残らない"
    assert connection_limit.bind_session("surplus", chosen, tmp_path) == chosen
