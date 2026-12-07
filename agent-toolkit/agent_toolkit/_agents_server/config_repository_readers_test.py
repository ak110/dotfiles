import json
import sys

import psutil
import pytest

from agent_toolkit._agents_server import service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._atk import config_repository_readers
from agent_toolkit._common import agents_generation_index, plugin_root_leases, state_paths
from agent_toolkit._common.next_action import ActionableError


@pytest.mark.parametrize("recorded", ["none", "legacy-exited", "compatible-stopped"])
def test_repository_format_does_not_wait_for_a_running_acceptor(tmp_path, monkeypatch, recorded):
    """管理サービスが稼働していなくても、旧版が使用中でなければ境界を書いて登録の変更を通す。  pyfltr: allow-comment"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(agents_generation_index, "generation_process_liveness", lambda _process: False)
    directory = tmp_path / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    if recorded == "legacy-exited":
        registry.reserve("old", tmp_path / "old", "2.310.3")
    elif recorded == "compatible-stopped":
        registry.reserve("new", tmp_path / "new", "2.311.2")
        registry.publish("new", endpoint="new-endpoint", process="stopped-process")
    config_repository_readers.require_compatible_readers()
    data = json.loads((directory / "generations.json").read_text(encoding="utf-8"))
    assert data["repository_reader_minimum"] == list(agents_generation_index.REPOSITORY_READER_MINIMUM)
    assert all(entry.get("retired") for entry in data["generations"].values() if entry["version"] == "2.310.3")
    if recorded == "compatible-stopped":
        assert data["generations"][data["current"]]["version"] == "2.311.2"
    before = (directory / "generations.json").read_bytes()
    assert config_repository_readers.prepare_separated_format()
    assert (directory / "generations.json").read_bytes() == before


@pytest.mark.parametrize("other", ["empty", "reserved", "exited", "running"])
def test_repository_cutover_keeps_uninitialized_namespaces_from_accepting_legacy(tmp_path, monkeypatch, other):
    standard, elevated = tmp_path / "standard", tmp_path / "elevated"
    monkeypatch.setattr(config_repository_readers, "_registry_directories", lambda: [standard, elevated])
    running = {"new-process", "old-process"} if other == "running" else {"new-process"}
    monkeypatch.setattr(agents_generation_index, "generation_process_liveness", lambda process: process in running)
    active, alternate = GenerationRegistry(standard), GenerationRegistry(elevated)
    active.reserve("new", tmp_path / "new", "2.311.2")
    active.publish("new", endpoint="new-endpoint", process="new-process")
    reservation = None if other == "empty" else alternate.reserve("old", tmp_path / "old", "2.310.3")
    if other in {"exited", "running"}:
        alternate.publish("old", endpoint="old-endpoint", process="old-process")

    if other == "running":
        assert not config_repository_readers.prepare_separated_format()
        previous = alternate.current()
        assert previous is not None and previous["generation"] == "old"
        running.remove("old-process")
    assert config_repository_readers.prepare_separated_format()
    current = active.current()
    assert current is not None and current["endpoint"] == "new-endpoint"
    recovered = alternate.reserve("old", tmp_path / "old", "2.310.3")
    assert recovered["generation"] == "new"
    assert "endpoint" not in recovered and recovered["process"] == "" and not recovered["ready"]
    if reservation is not None:
        assert reservation["epoch"] < recovered["epoch"]


def test_repository_format_changes_after_legacy_service_and_writer_finish(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    directory = tmp_path / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    running = {"old-process", "new-process"}
    monkeypatch.setattr(service_transport, "process_alive", lambda process: process in running)
    monkeypatch.setattr(agents_generation_index, "generation_process_liveness", lambda process: process in running)
    registry.reserve("old", tmp_path / "old", "2.310.3")
    registry.publish("old", endpoint="old-endpoint", process="old-process")
    registry.reserve("new", tmp_path / "new", "2.311.2")
    registry.publish("new", endpoint="new-endpoint", process="new-process")

    assert not config_repository_readers.prepare_separated_format()
    with pytest.raises(ActionableError, match="旧版を使う作業が残っています"):
        config_repository_readers.require_compatible_readers()
    running.remove("new-process")
    restored = registry.restore()
    assert restored is not None and restored["generation"] == "old"
    assert not config_repository_readers.prepare_separated_format()

    running.update({"new-restarted", "old-worker"})
    registry.publish("new", endpoint="new-endpoint", process="new-restarted")
    running.remove("old-process")
    (directory / "old.json").write_text(json.dumps({"process": "old-worker"}), encoding="utf-8")
    assert not config_repository_readers.prepare_separated_format()
    running.remove("old-worker")
    assert config_repository_readers.prepare_separated_format()
    assert registry.generations()["old"]["retired"] is True
    assert registry.reserve("old", tmp_path / "old", "2.310.3")["generation"] == "new"
    running.remove("new-restarted")
    restored = registry.restore()
    assert restored is not None and restored["generation"] == "new"
    with pytest.raises(ValueError, match="旧バージョンを受付先"):
        registry.publish("old", endpoint="old-endpoint", process="old-restarted")


def test_repository_changes_do_not_infer_a_running_legacy_reader_from_bad_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    directory = tmp_path / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    registry.reserve("old", tmp_path / "old", "2.310.3")
    (directory / "old.json").write_text("[]", encoding="utf-8")
    before = (directory / "generations.json").read_bytes()
    with pytest.raises(ActionableError, match="管理サービスの状態を確認できません") as error:
        config_repository_readers.require_compatible_readers()
    assert "atk agents list" in str(error.value.next_action)
    assert (directory / "generations.json").read_bytes() == before


def test_repository_change_cannot_claim_reader_liveness_after_access_denied(tmp_path, monkeypatch):
    """旧版の世代の生存を確かめられない時は保留する。互換の世代の生存は境界の判定に使わない。  pyfltr: allow-comment"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    directory = tmp_path / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    registry.reserve("uncertain", tmp_path / "uncertain", "2.310.3")
    registry.publish("uncertain", endpoint="test-endpoint", process="123:456")
    before = (directory / "generations.json").read_bytes()

    def inaccessible(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(agents_generation_index.psutil, "Process", inaccessible)
    assert agents_generation_index.generation_process_alive("123:456")
    with pytest.raises(ActionableError, match="管理サービスの状態を確認できません"):
        config_repository_readers.require_compatible_readers()
    assert (directory / "generations.json").read_bytes() == before


@pytest.mark.parametrize("same_process", (True, False))
def test_legacy_lease_must_confirm_identity_before_claiming_in_use(tmp_path, monkeypatch, same_process):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    directory = tmp_path / "services" / "agents-server"
    area = tmp_path / "legacy-plugin"
    root = area / "version"
    root.mkdir(parents=True)
    monkeypatch.setattr(plugin_root_leases, "completed_plugin_copy", lambda path: root if path == area else None)
    registry = GenerationRegistry(directory)
    registry.reserve("old", root, "2.310.3")
    with plugin_root_leases.plugin_root_lock(area):
        plugin_root_leases.register_plugin_root_use(area)
    [lease] = (tmp_path / "plugin-root-leases").glob("*.json")
    record = json.loads(lease.read_text(encoding="utf-8"))
    record.pop("start_id", None)
    if not same_process:
        record["created_at"] -= 60
    lease.write_text(json.dumps(record), encoding="utf-8")
    if not same_process and sys.platform == "win32":
        config_repository_readers.require_compatible_readers()
    else:
        message = "旧版を使う作業が残っています" if same_process else "管理サービスの状態を確認できません"
        with pytest.raises(ActionableError, match=message):
            config_repository_readers.require_compatible_readers()
    assert lease.exists() is (same_process or sys.platform != "win32")
