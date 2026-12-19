from __future__ import annotations

import os
import pathlib
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._common import delegated_session, message_format, session_registry
from agent_toolkit._hooks import work_contract

_WORK_CONTRACT_SKILL = "agent-toolkit/skills/work-contract/SKILL.md"


def test_delegated_reread_resolves_the_path_delivered_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    path = managed_temp.create_managed_temp("work-contract") / "work-contract.md"
    path.write_text("## 目的\n\n依頼を終える。\n", encoding="utf-8")
    notice = message_format.auto_message(
        f"{delegated_session.OWN_CONTRACT_LINE_PREFIX}{path}", source="agents-server", kind=delegated_session.OWN_CONTRACT_KIND
    )
    launch = SimpleNamespace(launch_info=SimpleNamespace(prompt=f"起動依頼\n\n{notice}"))
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    monkeypatch.setattr(session_registry, "resolve", lambda _session: SimpleNamespace(resume_info=launch, handoff_info=None))
    assert work_contract.record_path("session") == path


def test_existing_contract_is_not_a_input_ledger(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "work-contract.md"
    path.write_text("目的: A全体\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    observed = work_contract.observe_input("session")
    assert observed is not None
    notice, _ = observed
    assert str(path) in notice
    assert "目的: A全体" not in notice
    assert "作業契約の最終更新後の実ユーザー発話: 1件" in notice
    assert "最終更新: `" not in notice
    assert path.read_text(encoding="utf-8") == "目的: A全体\n"


def test_compact_contract_announces_location_without_body(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "work-contract.md"
    path.write_text("長" * 4001 + "\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    result = work_contract.notice("session")
    assert result is not None
    notice, details = result
    assert str(path) in notice and not details
    assert "長" * 50 not in notice
    assert "作業契約の原本を読み取りツールで全文読み" in notice
    assert "作業契約が4000文字を超えています" not in notice
    assert "作業が長引いても目的を見失わないよう" in notice
    assert all(heading in notice for heading in ("目的", "完遂事項", "守る制約"))
    assert "質問、状況照会、継続だけなら更新しない" in notice
    assert "「更新する時点」" in notice
    assert _WORK_CONTRACT_SKILL in notice
    assert "cat --" not in notice and "Get-Content" not in notice


def test_long_contract_is_reported_once_per_write(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "work-contract.md"
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    edit, shell = {"file_path": str(path), "content": "本文"}, {"command": f"cat {path}"}

    def save(size: int, at: int) -> None:
        path.write_text("長" * size + "\n", encoding="utf-8")
        os.utime(path, (at, at))

    assert work_contract.write_error("long", edit, writes=True) is None
    save(4000, 1_000_000_000)
    assert work_contract.write_error("long", edit, writes=True) is None
    save(4001, 1_000_000_001)
    assert work_contract.write_error("long", {"file_path": "README.md"}, writes=True) is None
    error = work_contract.write_error("long", edit, writes=True)
    assert error is not None and "作業契約が4000文字を超えています（4001文字）" in error and str(path) in error
    assert "長" * 50 not in error
    assert work_contract.write_error("long", shell, writes=False) is None
    save(4001, 1_000_000_002)
    assert work_contract.write_error("long", edit, writes=True) is not None
    path.write_bytes(b"\xff")
    assert work_contract.write_error("long", edit, writes=True) is None


def test_reading_unseen_long_contract_is_not_a_write(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "work-contract.md"
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    shell = {"command": f"cat {path}"}
    path.write_text("長" * 4001, encoding="utf-8")
    os.utime(path, (1_000_000_000, 1_000_000_000))
    assert work_contract.write_error("unseen", shell, writes=False) is None
    assert work_contract.write_error("unseen", shell, writes=False) is None
    os.utime(path, (1_000_000_001, 1_000_000_001))
    assert work_contract.write_error("unseen", shell, writes=False) is not None


def test_unreadable_contract_reports_diagnostic(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "work-contract.md"
    path.write_bytes(b"\xff\xfe\x00broken")
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    result = work_contract.notice("session")
    assert result is not None
    notice, details = result
    assert "現行の作業契約を読めない（UnicodeDecodeError）" in notice
    assert details.startswith("診断: UnicodeDecodeError: ")
    assert str(path) in notice
    assert "「更新する時点」" in notice
    assert _WORK_CONTRACT_SKILL in notice
    assert "cat --" not in notice and "Get-Content" not in notice


def test_missing_contract_has_no_notice(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(work_contract, "record_path", lambda _session: tmp_path / "work-contract.md")
    assert work_contract.notice("session") is None


def test_read_instruction_preserves_external_path():
    path = pathlib.Path("a b'c/work-contract.md")
    instruction = work_contract.short_notice(path)
    assert str(path) in instruction
    assert "cat --" not in instruction and "Get-Content" not in instruction


def test_input_count_since_update_distinguishes_first_observation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契約の更新後の実ユーザー発話を数え、初回観測より前を0件と表示しない。"""
    path = tmp_path / "work-contract.md"
    path.write_text("目的: A\n", encoding="utf-8")
    os.utime(path, (1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    first = work_contract.observe_input("counting")
    second = work_contract.observe_input("counting")
    assert first is not None and "作業契約の最終更新後の実ユーザー発話: 1件（今回を含む。初回観測より前は不明）" in first[0]
    assert second is not None and "作業契約の最終更新後の実ユーザー発話: 2件（今回を含む。初回観測より前は不明）" in second[0]
    assert "更新漏れの件数ではない" in second[0]
    path.write_text("目的: A\n要件: B\n", encoding="utf-8")
    os.utime(path, (1_000_000_100, 1_000_000_100))
    updated = work_contract.observe_input("counting")
    assert updated is not None and "作業契約の最終更新後の実ユーザー発話: 1件（今回を含む）" in updated[0]
    assert "最終更新: `" not in updated


def test_owned_delegations_do_not_reread_unchanged_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    settled = 1_000_000_000
    directory = session_registry.registry_directory()
    for index in range(5):
        session_registry.publish(
            f"child-{index}",
            state=session_registry.PublicationState.PENDING_RUNNING,
            engine="claude",
            launcher_session_id="owner" if index < 3 else "other",
        )
        os.utime(directory / f"child-{index}.json", (settled, settled))
    expected = {"child-0", "child-1", "child-2"}
    assert work_contract.owned_delegations("owner") == expected

    reads: list[pathlib.Path] = []
    for name in ("read_bytes", "read_text"):
        original = getattr(pathlib.Path, name)

        def recording(path: pathlib.Path, *args: object, _original=original, **kwargs: object) -> object:
            if path.parent == directory:
                reads.append(path)
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, name, recording)
    assert work_contract.owned_delegations("owner") == expected
    assert not reads

    session_registry.publish(
        "child-3", state=session_registry.PublicationState.PENDING_RUNNING, engine="claude", launcher_session_id="owner"
    )
    reads.clear()
    assert work_contract.owned_delegations("owner") == expected | {"child-3"}
    assert reads == [directory / "child-3.json"]
