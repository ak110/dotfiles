"""管理サービスの代わりにreadyを書き、pingと公開へ応答する起動スクリプトを置く。  pyfltr: allow-comment"""

import pathlib

from agent_toolkit._agents_server import service_forward

_SERVICE_STAND_IN = """
import json, os, pathlib, sys, time
sys.path.insert(0, {code!r})
from agent_toolkit._agents_server import service_transport
from agent_toolkit._common.atomic_file import atomic_write

directory, generation = pathlib.Path(sys.argv[-2]), sys.argv[-1]
signals = pathlib.Path({signals!r})
(signals / "environment.json").write_text(json.dumps(dict(os.environ)), encoding="utf-8")
address = service_transport.endpoint(directory, generation)
with service_transport.listen(address) as listener:
    (signals / "listening").touch()
    deadline = time.monotonic() + 30
    while not (signals / "go").exists():
        if time.monotonic() > deadline:
            raise SystemExit("ready記録を置く合図が届かない")
        time.sleep(0.01)
    record = {{
        "generation": generation,
        "endpoint": address,
        "process": service_transport.process_identity(os.getpid()),
    }}
    atomic_write(directory / f"{{generation}}.json", json.dumps(record))
    while True:
        try:
            peer = listener.accept()
        except TimeoutError:
            continue
        with peer:
            operation = service_transport.receive(peer)["operation"]
            result = {{"generation": generation}} if operation == "ping" else record
            service_transport.send(peer, {{"result": result}})
        if operation == "publish":
            break
"""


def write_service_stand_in(root: pathlib.Path, signals: pathlib.Path) -> None:
    """`root`の`scripts/launch.py`へ代替サービスを置く。  pyfltr: allow-comment

    代替サービスは起動時の環境を`signals/environment.json`へ書き、`signals/go`が置かれてからreadyを書く。
    """
    code = pathlib.Path(service_forward.__file__).resolve().parents[2]
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "launch.py").write_text(
        _SERVICE_STAND_IN.format(code=str(code), signals=str(signals)), encoding="utf-8"
    )
