"""process-loopの起動・担当の終了の案内・伝言・停止を、部品を差し替えずに実プロセスで通す。  pyfltr: allow-comment

`process_loop_paths_test.py`が偽物に置き換える、スーパーバイザーが呼ぶ`atk`の子、待機の子、待機の記録、担当のプロセスを確かめる。
モデルのCLIだけを、決めた応答を返す`chaos_engine.py`に置き換える。
"""

import json
import pathlib
import sys
import uuid

import pytest

from agent_toolkit._atk.loop import children
from agent_toolkit._testing.chaos_world import until, world


@pytest.mark.real_host
@pytest.mark.timeout(240)
@pytest.mark.usefixtures("share_package_caches", "share_mise_storage")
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
        code, out = w.atk("wi", "process-loop", "tell", "経路の伝言", session=str(uuid.uuid4()))
        assert code == 0, out
        delivered = ""
        # 担当の終了の記録が伝言より遅れると、次の起こしで届く。  # pyfltr: allow-comment
        for woken in (1, 2):
            w.finish(orchestrator)
            until(lambda woken=woken: len(w.turns(orchestrator)) > woken, 60, "オーケストレーターが起きる", AssertionError)
            delivered += w.turns(orchestrator)[woken]["text"]
            if worker in delivered:
                break
        assert worker in delivered
        assert "経路の伝言" in delivered

        code, out = w.atk("wi", "process-loop", "stop")
        assert code == 0, out
        w.finish(orchestrator)
        assert w.stopped(60) == 0
