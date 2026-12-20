"""期限切れの領域を保存先にする管理サービスを、掃引が領域を消す前に止めることの試験。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import time
from types import SimpleNamespace

import pytest

from agent_toolkit._atk.managed_temp import sweep
from agent_toolkit._atk.managed_temp.sweep_test_support import _NOW, _area
from agent_toolkit._atk.managed_temp.sweep_test_support import _default_free_ratio as _default_free_ratio
from agent_toolkit._common import service_processes
from agent_toolkit._testing import late_descendant

pytestmark = [pytest.mark.windows, pytest.mark.usefixtures("own_process_tree")]

_NAMESPACE = pathlib.Path("trial/state/agent-toolkit/services/agents-server")


def _trial(name: str, *, days: float) -> pathlib.Path:
    """試行の領域を作り、サービスが書き続ける負荷の記録だけを今の時刻にする。  pyfltr: allow-comment"""
    area = _area(name, days=days, files={"note.txt": "x", str(_NAMESPACE / "generation.load.json"): "{}"})
    stamp = _NOW.timestamp()
    for path in (area / _NAMESPACE / "generation.load.json", area / _NAMESPACE, (area / _NAMESPACE).parent):
        os.utime(path, (stamp, stamp))
    return area


@pytest.fixture(autouse=True)
def _enough_space(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=90))


def test_expired_area_stops_its_service_and_keeps_others(tmp_path: pathlib.Path) -> None:
    expired, current = _trial("trial-expired", days=8), _trial("trial-current", days=1)
    script = "agent_toolkit/_agents_server/service.py"
    with (
        late_descendant.held_process(tmp_path, script, str(expired / _NAMESPACE), "generation") as stopped,
        late_descendant.held_process(tmp_path, script, str(current / _NAMESPACE), "generation") as running,
    ):
        result = sweep.sweep_managed_temp(now=_NOW, force=True)

        assert result.deleted == [expired] and not result.failed
        assert not expired.exists()
        deadline = time.monotonic() + 10
        while stopped.poll() is None:
            assert time.monotonic() < deadline, "消した領域のサービスが残る"
            time.sleep(0.01)
        assert current.exists() and running.poll() is None


def test_area_is_kept_when_its_service_cannot_be_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    expired = _trial("trial-expired", days=8)

    def refuse(state_base: pathlib.Path) -> None:
        assert state_base == expired / "trial/state"
        raise RuntimeError("残るPID 10")

    monkeypatch.setattr(service_processes, "stop", refuse)
    result = sweep.sweep_managed_temp(now=_NOW, force=True)

    assert expired.exists() and not result.deleted
    [(path, reason)] = result.failed
    assert path == expired and "残るPID 10" in reason
