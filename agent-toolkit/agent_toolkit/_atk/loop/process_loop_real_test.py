import json
import pathlib
import sys
import uuid

import pytest

from agent_toolkit._atk.loop import children
from agent_toolkit._testing.chaos_world import until, world


@pytest.mark.real_host
@pytest.mark.timeout(240)
@pytest.mark.usefixtures("share_package_caches")
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="実プロセスの土台はLinuxのシェルとprocfsを使う")
def test_worker_end_and_tell_reach_the_orchestrator_through_real_processes(tmp_path: pathlib.Path) -> None:
    with world(children.PLUGIN_ROOT, tmp_path / "world") as w:
        orchestrator = w.supervise()
        launch = {
            "cwd": str(w.work),
            "mode": "delegate",
            "model_type": "execute",
            "prompt": 'CHAOS{"result": "状態: completed\\n結果: 経路の結果"} 経路の仕事をする',
        }
        inside = w.inside(orchestrator)
        code, out = w.atk("agents", "start", "--arguments", json.dumps(launch, ensure_ascii=False), session=inside)
        assert code == 0, out
        worker = json.loads(out[out.index("{") :])["session_id"]
        code, out = w.atk("agents", "wait", session=inside)
        assert code == 0 and "not_waited" in out, f"オーケストレーターが担当の終わりを待った: {out}"
        # 担当の正常な終了は次の契機まで待たせるため、伝言が先に渡ると、期限まで届かない。 pyfltr: allow-comment(判断の理由)
        (state,) = w.storage.rglob("process-loop/supervisor/state.json")
        until(lambda: worker in state.read_text(encoding="utf-8"), 60, "担当の終了の取り込み", AssertionError)
        code, out = w.atk("wi", "process-loop", "tell", "経路の伝言", session=str(uuid.uuid4()))
        assert code == 0, out
        w.finish(orchestrator)
        # 伝言の確認は60秒、点検は30秒の間隔なので、届くまで最長で約90秒かかる。 pyfltr: allow-comment(判断の理由)
        until(lambda: len(w.turns(orchestrator)) > 1, 120, "オーケストレーターが起きる", AssertionError)
        delivered = w.turns(orchestrator)[1]["text"]
        assert worker in delivered
        assert "経路の伝言" in delivered

        code, out = w.atk("wi", "process-loop", "stop")
        assert code == 0, out
        w.finish(orchestrator)
        assert w.stopped(60) == 0
