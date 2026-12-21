import logging
import os
from pathlib import Path
from typing import Any

import pytest
from agent_toolkit._agents_server import service_prune, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import dotfiles_mode, service_distribution, windows_security

from pytools._internal import log_format, prune_agents_generations

_DEAD = "999999999:1"


def _area_with_old_generation(directory: Path, root: Path) -> None:
    """生きている受付先でない旧世代と、それより新しい受付先を持つ管理領域を作る。  pyfltr: allow-comment"""
    registry = GenerationRegistry(directory)
    registry.reserve("old", root, "1.0.0")
    registry.publish("old", endpoint="old", process=service_transport.process_identity(os.getpid()))
    registry.reserve("current", root, "1.0.1")
    registry.publish("current", endpoint="current", process=_DEAD)


def test_run_requests_retire_of_old_generation_in_isolated_area(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """process-loopの管理サービスが動く隔離領域の旧世代にも終了を求め、領域を見分けられる形で報告する。  pyfltr: allow-comment

    2026-12-07のeuryaleで、隔離領域の旧世代2つがupdate-dotfilesの片付けの対象から外れて1日以上残った。
    """
    base = tmp_path / "services" / "agents-server"
    base.mkdir(parents=True)
    source = tmp_path / "dotfiles" / "agent-toolkit"
    source.mkdir(parents=True)
    isolated = service_distribution.scoped_namespace(
        base, f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{os.path.normcase(str(source.resolve()))}"
    )
    isolated.mkdir()
    _area_with_old_generation(isolated, source)
    requested: list[dict[str, Any]] = []

    def request_shutdown(target: dict[str, Any]) -> list[str]:
        requested.append(target)
        return ["会話1件（接続中0件）"]

    monkeypatch.setattr(dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(windows_security, "is_elevated_above_user_processes", lambda: False)
    monkeypatch.setattr(service_distribution, "normal_namespace", lambda _caller: base)
    monkeypatch.setattr(service_prune, "_service_processes", list)
    monkeypatch.setattr(service_prune, "_request_shutdown", request_shutdown)

    with caplog.at_level(logging.INFO, logger=prune_agents_generations.__name__):
        outcome = prune_agents_generations.run()

    assert [target["generation"] for target in requested] == ["old"]
    assert outcome.failure is None
    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 1
    assert f"隔離領域（配布元 {log_format.home_short(source.resolve())}）" in lines[0]
    # pyfltr: allow-comment 旧世代のプロセスはこの試験自身のため、止めずに残す。
    assert "残置1件" in lines[0] and "片付けを実行しているプロセス自身" in lines[0]


def test_run_reports_removed_isolated_areas_in_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """使い終わった隔離領域の削除は、領域ごとではなく件数の1行で示し、削除した領域を作り直さない。  pyfltr: allow-comment"""
    base = tmp_path / "services" / "agents-server"
    base.mkdir(parents=True)
    areas = [base.with_name(f"{base.name}-isolated-{name * 64}") for name in "ab"]
    for directory in areas:
        registry = GenerationRegistry(directory)
        registry.reserve("old", tmp_path / "gone", "1.0.0")
        registry.publish("old", endpoint="old", process=_DEAD)
        os.utime(directory / "generations.json", (1.0, 1.0))
    monkeypatch.setattr(dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(windows_security, "is_elevated_above_user_processes", lambda: False)
    monkeypatch.setattr(service_distribution, "normal_namespace", lambda _caller: base)
    monkeypatch.setattr(service_prune, "_service_processes", list)

    with caplog.at_level(logging.INFO, logger=prune_agents_generations.__name__):
        outcome = prune_agents_generations.run()

    assert outcome.failure is None and outcome.changed
    assert [record.getMessage().strip() for record in caplog.records] == ["agents_server: 使い終わった隔離領域2件を削除"]
    assert not any(directory.exists() for directory in areas)


def test_run_continues_other_areas_after_one_area_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "services" / "agents-server"
    broken = base.with_name(f"{base.name}-isolated-broken")
    healthy = base.with_name(f"{base.name}-isolated-healthy")
    for directory in (base, broken, healthy):
        directory.mkdir(parents=True)
        _area_with_old_generation(directory, tmp_path)
    requested: list[Path] = []
    original = service_prune.prune

    def prune(directory: Path, **kwargs: Any) -> service_prune.PruneReport:
        if directory == broken:
            raise OSError("generations.lock")
        requested.append(directory)
        return original(directory, **kwargs)

    monkeypatch.setattr(dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(windows_security, "is_elevated_above_user_processes", lambda: False)
    monkeypatch.setattr(service_distribution, "normal_namespace", lambda _caller: base)
    monkeypatch.setattr(service_prune, "_service_processes", list)
    monkeypatch.setattr(service_prune, "_request_shutdown", lambda _target: ["会話1件（接続中0件）"])
    monkeypatch.setattr(service_prune, "prune", prune)

    outcome = prune_agents_generations.run()

    assert requested == [base, healthy]
    assert outcome.failure is not None and "隔離領域（broken）" in outcome.failure and "generations.lock" in outcome.failure
