import hashlib
import json
import os
import pathlib
import shutil
import sys
import time

import pytest

from agent_toolkit._agents_server import service_transport
from agent_toolkit._common import (
    delegated_session,
    plugin_root_leases,
    runtime_environment,
    service_distribution,
    state_paths,
)


@pytest.mark.parametrize("changed", ["agent_toolkit/service.py", "scripts/launch.py", "skills/role.subagent.md"])
def test_only_published_source_and_distribution_contents_use_normal_service(tmp_path, monkeypatch, changed):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    normal = tmp_path / "normal"
    paths = ["agent_toolkit/service.py", "scripts/launch.py", "skills/role.subagent.md"]
    for name in paths:
        path = normal / name
        path.parent.mkdir(parents=True)
        path.write_text(name, encoding="utf-8")
    caller = runtime_environment.CallerContext({}, tmp_path)
    base = service_transport.namespace(caller)

    def route(root: pathlib.Path, context=caller) -> pathlib.Path:
        return service_transport.namespace(service_transport.plugin_caller(context, root))

    assert route(normal) != base
    assert not base.exists()
    base.mkdir(parents=True)
    service_distribution.publish(base, service_distribution.identity(normal))
    original = (base / "published-distributions.json").read_bytes()
    assert route(normal) == base
    development = tmp_path / "development"
    shutil.copytree(normal, development)
    assert route(development) == base
    (development / changed).write_text("別の場所で開発中の内容", encoding="utf-8")
    assert route(development) != base
    held = tmp_path / "copy" / "normal"
    shutil.copytree(normal, held)
    (held.parent / ".agent-toolkit-plugin-root.json").write_text(
        json.dumps({"source": str(normal), "root_name": "normal"}), encoding="utf-8"
    )
    assert route(held) == base
    (held / changed).write_text("開発中の内容", encoding="utf-8")
    assert route(held) != base
    (normal / changed).write_text("開発中の内容", encoding="utf-8")
    assert route(normal) == route(held)
    observation = runtime_environment.CallerContext({service_distribution.SCOPE_ENV: "verification"}, tmp_path)
    assert route(normal, observation) == route(development, observation) != base
    assert (base / "published-distributions.json").read_bytes() == original
    assert not (base / "generations.json").exists()


def test_orphaned_marker_keeps_published_distribution_in_normal_service(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    caller = runtime_environment.CallerContext({}, tmp_path)
    base = service_transport.namespace(caller)
    base.mkdir(parents=True)
    root = _distribution(tmp_path / "plugins" / "agent-toolkit" / "1.0.0")
    service_distribution.publish(base, service_distribution.identity(root))
    plugin_caller = service_transport.plugin_caller(caller, root)
    assert service_distribution.isolated_scope(base, root) is None
    (root / ".orphaned_at").write_text("1764567267000", encoding="utf-8")
    (root / "agent_toolkit" / ".orphaned_at").write_text("1764567267000", encoding="utf-8")
    (root / ".dotfiles-retired-holders.json").write_text("[]", encoding="utf-8")
    assert service_distribution.isolated_scope(base, root) is None
    assert service_transport.namespace(plugin_caller) == base
    (root / "agent_toolkit" / "agents_server_mcp.py").write_text("開発中の内容", encoding="utf-8")
    assert service_distribution.isolated_scope(base, root) is not None
    assert service_transport.namespace(service_transport.plugin_caller(caller, root)) != base


def test_retained_copy_stays_in_normal_service_after_source_is_republished(tmp_path, monkeypatch):
    """配布元を再公開しても、旧内容の保持コピーで動く会話は通常領域にとどまる。  pyfltr: allow-comment

    2026-12-02と12-04に、checkout内の固定パスの配布元の再公開で旧内容の記録が上書きされ、
    保持コピーから転送するオーケストレーターが隔離領域と判定されて「異なる管理領域への転送はできません」で拒否された。
    """
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    caller = runtime_environment.CallerContext({}, tmp_path)
    base = service_transport.namespace(caller)
    base.mkdir(parents=True)
    source = _distribution(tmp_path / "dotfiles" / "agent-toolkit-agy")
    service_distribution.publish(base, service_distribution.identity(source))
    held = tmp_path / "copy" / "agent-toolkit-agy"
    shutil.copytree(source, held)
    (held.parent / ".agent-toolkit-plugin-root.json").write_text(
        json.dumps({"source": str(source), "root_name": held.name}), encoding="utf-8"
    )
    conversation = service_transport.plugin_caller(caller, held)
    assert service_transport.namespaces(conversation) == (base,)

    (source / "agent_toolkit" / "agents_server_mcp.py").write_text("次の版", encoding="utf-8")
    service_distribution.publish(base, service_distribution.identity(source))

    assert service_transport.namespace(service_transport.plugin_caller(caller, source)) == base
    assert service_transport.namespaces(conversation) == (base,)


def test_publish_keeps_bounded_history_per_source_and_reads_older_records(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    (tmp_path / "published-distributions.json").write_text(json.dumps({"/old": "d0"}), encoding="utf-8")
    for index in range(40):
        service_distribution.publish(tmp_path, ("/src", f"d{index}"))
    service_distribution.publish(tmp_path, ("/src", "d39"))
    entries = json.loads((tmp_path / "published-distributions.json").read_text(encoding="utf-8"))
    assert entries["/old\0d0"] == "d0"
    assert sorted(value for key, value in entries.items() if key.startswith("/src\0")) == sorted(f"d{i}" for i in range(8, 40))


def test_publish_keeps_records_of_retained_copies_beyond_the_per_source_cap(tmp_path, monkeypatch):
    """再公開が件数上限を超えても、保持コピーが使われる内容の記録は消さず、その会話を隔離しない。  pyfltr: allow-comment"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    source = _distribution(tmp_path / "dotfiles" / "agent-toolkit-agy")
    area = tmp_path / "managed-temp" / "agents-server-plugin-root-shared-held"
    held = area / source.name
    shutil.copytree(source, held)
    (area / ".agent-toolkit-plugin-root.json").write_text(
        json.dumps({"source": str(source), "version": "1.0.0", "root_name": held.name}), encoding="utf-8"
    )
    plugin_root_leases.register_plugin_root_use(area)
    base = tmp_path / "agents-server"
    base.mkdir()
    service_distribution.publish(base, service_distribution.identity(source))
    for index in range(40):
        (source / "agent_toolkit" / "agents_server_mcp.py").write_text(f"版{index}", encoding="utf-8")
        service_distribution.publish(base, service_distribution.identity(source))

    assert service_distribution.isolated_scope(base, held) is None
    entries = json.loads((base / "published-distributions.json").read_text(encoding="utf-8"))
    assert len(entries) == 33


def test_scope_judged_by_older_rules_is_judged_again_by_receiver(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    caller = runtime_environment.CallerContext({}, tmp_path)
    base = service_transport.namespace(caller)
    base.mkdir(parents=True)
    root = _distribution(tmp_path / "plugins" / "agent-toolkit" / "1.0.0")
    scope = service_distribution.isolated_scope(base, root)
    assert scope is not None
    service_distribution.publish(base, service_distribution.identity(root))
    environment = {delegated_session.CALLER_PLUGIN_ROOT_ENV: str(root), service_distribution.SCOPE_ENV: scope}
    older = runtime_environment.CallerContext(environment, tmp_path)
    isolated = service_transport.namespace(older)
    assert service_transport.namespaces(older) == (isolated, base)
    (root / "agent_toolkit" / "agents_server_mcp.py").write_text("開発中の内容", encoding="utf-8")
    assert service_transport.namespaces(older) == (isolated,)
    verification = runtime_environment.CallerContext({service_distribution.SCOPE_ENV: "verification"}, tmp_path)
    assert service_transport.namespaces(verification) == (service_transport.namespace(verification),)


def _distribution(root: pathlib.Path) -> pathlib.Path:
    for name in ("scripts/launch.py", "agent_toolkit/agents_server_mcp.py", "agent_toolkit/_agents_server/service.py"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    return root


def test_namespace_rechecks_after_coarse_timestamp_settles(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    root = tmp_path / "approved"
    root.mkdir()
    path = root / "file"
    path.write_text("body", encoding="utf-8")
    caller = runtime_environment.CallerContext({delegated_session.CALLER_PLUGIN_ROOT_ENV: str(root)}, tmp_path)
    base = service_distribution.normal_namespace(caller)
    base.mkdir(parents=True)
    service_distribution.publish(base, service_distribution.identity(root))

    second_ns = 1_000_000_000
    artificial_second = time.time_ns() // second_ns * second_ns
    clock = [artificial_second + second_ns // 2]
    stamp = service_distribution._stamp
    monkeypatch.setattr(service_distribution, "_stamp", lambda info: (*stamp(info)[:-2], artificial_second, artificial_second))
    monkeypatch.setattr(service_distribution.time, "time_ns", lambda: clock[0])
    assert service_transport.namespace(caller) == base
    path.write_text("edit", encoding="utf-8")
    clock[0] += second_ns
    assert service_transport.namespace(caller) != base


_OLD_NS = 1_000_000_000_000_000_000


def test_generated_directories_do_not_invalidate_observed_distribution(tmp_path):
    root = _distribution(tmp_path / "published")
    observed = service_distribution._read_distribution(root)
    cache = root / "agent_toolkit" / "__pycache__"
    cache.mkdir()
    (cache / "service.cpython-315.pyc").write_bytes(b"compiled")
    os.utime(root / "agent_toolkit", ns=(_OLD_NS, _OLD_NS))
    assert observed.unchanged()
    assert service_distribution._read_distribution(root).digest == observed.digest
    (root / "agent_toolkit" / "added.py").write_text("added", encoding="utf-8")
    os.utime(root / "agent_toolkit", ns=(_OLD_NS, _OLD_NS))
    assert not observed.unchanged()
    assert [item.split(" ")[0] for item in observed.changes()] == [str(root / "agent_toolkit")]


def test_change_during_read_names_the_changed_paths(tmp_path, monkeypatch):
    root = _distribution(tmp_path / "published")
    digest = hashlib.file_digest
    changed: list[pathlib.Path] = []

    def change_while_reading(stream, algorithm):
        if not changed:
            folder = pathlib.Path(stream.name).parent
            (folder / "added.py").write_text("added", encoding="utf-8")
            os.utime(folder, ns=(_OLD_NS, _OLD_NS))
            changed.append(folder)
        return digest(stream, algorithm)

    monkeypatch.setattr(service_distribution.hashlib, "file_digest", change_while_reading)
    with pytest.raises(ValueError, match="読取中に配布物が変化した") as error:
        service_distribution._read_distribution(root)
    assert str(changed[0]) in str(error.value)


@pytest.mark.skipif(sys.platform == "win32", reason="Windowsの`st_ctime_ns`は作成時刻で、リンクの増減では変わらない")
@pytest.mark.parametrize("rewrite", [False, True])
def test_link_count_changes_during_read_are_not_content_changes(tmp_path, monkeypatch, rewrite):
    """別の版のハードリンクの公開・削除では読取が成功し、時刻を戻した書き換えは検出する。  pyfltr: allow-comment"""
    root = _distribution(tmp_path / "published")
    expected = service_distribution.content_digest(root)
    digest = hashlib.file_digest
    changed: list[pathlib.Path] = []

    def link_while_reading(stream, algorithm):
        result = digest(stream, algorithm)
        if not changed:
            path = pathlib.Path(stream.name)
            changed.append(path)
            before = path.stat()
            # ファイルシステムの時刻はカーネルの刻みでしか進まないため、変わるまで繰り返す。  # pyfltr: allow-comment
            while path.stat().st_ctime_ns == before.st_ctime_ns:
                if rewrite:
                    path.write_bytes(b"x" * before.st_size)
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                else:
                    os.link(path, tmp_path / "other-release")
                    (tmp_path / "other-release").unlink()
        return result

    monkeypatch.setattr(service_distribution.hashlib, "file_digest", link_while_reading)
    if rewrite:
        with pytest.raises(ValueError, match="読取中に配布物が変化した") as error:
            service_distribution.content_digest(root)
        assert str(changed[0]) in str(error.value)
    else:
        assert service_distribution.content_digest(root) == expected


def _after_coarse_timestamps_settle(monkeypatch) -> None:
    """時刻が1秒単位のファイルシステム（ext3など）でも、書いた直後の配布物を保存の対象にする。  pyfltr: allow-comment

    秒の境界ちょうどの時刻は次の1秒まで変化を見分けられないため、実装はその間の観測を保存しない。
    書いた直後に照会する試験では、時計を2秒進めてその待ちが済んだ状態にする。
    """
    real = service_distribution.time.time_ns
    monkeypatch.setattr(service_distribution.time, "time_ns", lambda: real() + 2_000_000_000)


def test_stored_observation_skips_hashing_in_the_next_process_until_the_distribution_changes(tmp_path, monkeypatch):
    """中継とCLIの起動ごとに配布物の全ファイルをハッシュせず、内容が変われば計算し直す。  pyfltr: allow-comment"""
    store = tmp_path / "state" / "services" / "distribution-digests"
    root = _distribution(tmp_path / "published")
    _after_coarse_timestamps_settle(monkeypatch)

    def current(target: pathlib.Path) -> str:
        return service_distribution._current_digest(target, store)

    first = current(root)
    assert first == service_distribution.content_digest(root)

    def no_hashing(*_args, **_kwargs):
        raise AssertionError("保存した観測を使わずにハッシュを計算した")

    service_distribution._cached_observation.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(service_distribution.hashlib, "file_digest", no_hashing)
        assert current(root) == first

    service_distribution._cached_observation.cache_clear()
    (root / "scripts" / "launch.py").write_text("changed", encoding="utf-8")
    changed = current(root)
    assert changed != first
    assert changed == service_distribution.content_digest(root)

    service_distribution._cached_observation.cache_clear()
    stored = service_distribution._store_path(store, root)
    stored.write_text("{", encoding="utf-8")
    assert current(root) == changed, "読めない保存は使わずに計算し直す"


def test_stored_observations_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(service_distribution, "_STORED_LIMIT", 2)
    _after_coarse_timestamps_settle(monkeypatch)
    store = tmp_path / "distribution-digests"
    for index in range(3):
        service_distribution._current_digest(_distribution(tmp_path / f"published-{index}"), store)
    assert len(list(store.glob("*.json"))) == 2


def test_session_copy_uses_the_runtime_it_records_and_other_copies_stay_isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    caller = runtime_environment.CallerContext({}, tmp_path)
    base = service_transport.namespace(caller)
    base.mkdir(parents=True)
    runtime = _distribution(tmp_path / "runtime" / "agent-toolkit")
    service_distribution.publish(base, service_distribution.identity(runtime))
    staged = tmp_path / "claude-plugin-input" / "agent-toolkit"
    shutil.copytree(runtime, staged)
    (staged / ".mcp.json").write_text(json.dumps({"root": str(staged)}), encoding="utf-8")

    def route(root: pathlib.Path) -> pathlib.Path:
        return service_transport.namespace(service_transport.plugin_caller(caller, root))

    assert route(staged) != base
    (staged / service_distribution.SERVICE_ROOT_MARKER).write_text(json.dumps({"root": str(runtime)}), encoding="utf-8")
    assert route(staged) == base
    (staged / service_distribution.SERVICE_ROOT_MARKER).write_text(json.dumps({"root": "relative"}), encoding="utf-8")
    assert route(staged) != base
