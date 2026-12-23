"""モデルを呼ばない担当でprocess-loop全体を動かし、障害と同時実行を重ねて守る条件を確かめる。  pyfltr: allow-comment

場面は`agent_toolkit/_testing/chaos_scenes.py`にある。1つずつ、普段の環境から切り離した保存先で実プロセスとして動かす。
`--plugin`に別の版の`agent-toolkit`を渡すと、同じ場面をその版で動かす（担当ごとのプロセスで動く版に限る）。Linuxだけで動く。
全部で約15分かかる。`--storm`は、障害と操作を乱数で重ねる場面（`chaos_storm.py`）を、種を変えて繰り返す。
負荷をほかの作業へ広げないため、自分の優先度を最も低くする。

終了コードは、条件が全部守られれば0、破れたものがあれば1、確かめられなかったものだけがあれば2。
"""

import argparse
import functools
import os
import pathlib
import signal
import sys
import tempfile
import time
from collections.abc import Callable

from agent_toolkit._testing import chaos_scenes, chaos_storm, chaos_world

_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _run(name: str, scene: Callable[[chaos_world.World], str], plugin: pathlib.Path, root: pathlib.Path, *, keep: bool) -> str:
    try:
        with chaos_world.world(plugin, root, keep=keep) as current:
            detail = scene(current)
        status = "守られた"
    except chaos_world.SceneFailed as error:
        status, detail = "破れた", "\n".join((str(error), *getattr(error, "__notes__", ())))
    except chaos_world.NotReady as error:
        status, detail = "確かめられない", "\n".join((str(error), *getattr(error, "__notes__", ())))
    if not keep and root.exists():
        status, detail = "破れた", f"{detail}。終わった後にファイルが残った: {root}"
    print(f"{status}: {name}: {detail}", flush=True)
    return status


def _stop(number: int, _frame: object) -> None:
    """時間切れや停止で終わる時も、場面の後始末を通す。後始末の間は、次の停止を受け付けない。  pyfltr: allow-comment"""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    sys.exit(128 + number)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("scenes", nargs="*", metavar="場面", help=f"省くと全部。{'、'.join(chaos_scenes.SCENES)}")
    parser.add_argument("--storm", type=int, default=0, metavar="回数", help="障害と操作を乱数で重ねる場面を動かす回数")
    parser.add_argument("--seed", type=int, default=1, help="`--storm`の最初の回の乱数の種。次の回は1ずつ増える（既定1）")
    parser.add_argument("--plugin", type=pathlib.Path, default=_ROOT / "agent-toolkit", help="調べる版の`agent-toolkit`")
    parser.add_argument("--keep", action="store_true", help="保存先と記録を残し、場所を表示する")
    parser.add_argument("--root", type=pathlib.Path, help="保存先を作る場所（既定は一時領域）")
    arguments = parser.parse_args(argv)
    if unknown := set(arguments.scenes) - chaos_scenes.SCENES.keys():
        parser.error(f"場面の名前が違う: {'、'.join(sorted(unknown))}")
    names = arguments.scenes or ([] if arguments.storm else list(chaos_scenes.SCENES))
    scenes = {name: chaos_scenes.SCENES[name] for name in names}
    for seed in range(arguments.seed, arguments.seed + arguments.storm):
        scenes[f"storm-{seed}"] = functools.partial(chaos_storm.storm, seed=seed)
    if sys.platform != "linux":
        parser.error("Linuxで実行する")
    os.nice(19)
    signal.signal(signal.SIGTERM, _stop)
    base = pathlib.Path(tempfile.mkdtemp(prefix="chaos-", dir=arguments.root))
    if arguments.keep:
        print(f"保存先: {base}", flush=True)
    began = time.monotonic()
    try:
        results = [_run(name, scene, arguments.plugin, base / name, keep=arguments.keep) for name, scene in scenes.items()]
    finally:
        if not arguments.keep and not any(base.iterdir()):
            base.rmdir()
    print(f"{len(results)}場面、{time.monotonic() - began:.0f}秒", flush=True)
    return 1 if "破れた" in results else 2 if "確かめられない" in results else 0


if __name__ == "__main__":
    raise SystemExit(main())
