"""管理サービス、process-loop、複数の担当へ、障害と同時実行を重ねる場面。  pyfltr: allow-comment

どれも公開のコマンド、MCP、保存先の範囲、偽のエンジンの記録だけを見る。製品の内部の関数は呼ばない。
条件が破れたら`SceneFailed`、条件を確かめる所まで進めなかったら`NotReady`を送出する。
"""

from __future__ import annotations

import concurrent.futures
import json
import pathlib
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

import psutil

from agent_toolkit._testing.chaos_world import NotReady, SceneFailed, World, until, world

CPU_LIMIT = 0.5
"""担当10人で管理サービスが使ってよいCPUのコア数。  pyfltr: allow-comment"""
_WORKERS = 10
_MEASURE_SECONDS = 60


def _work(**plan: object) -> str:
    return f"CHAOS{json.dumps({'sleep': 900, **plan}, ensure_ascii=False)} 場面の仕事をする"


def _launch(directory: pathlib.Path | str, **plan: object) -> dict[str, str]:
    return {"cwd": str(directory), "mode": "delegate", "prompt": _work(**plan), "model_type": "execute"}


def _started(answer: Mapping[str, Any]) -> str:
    if not isinstance(identifier := answer.get("session_id"), str):
        raise NotReady(f"担当を起動できない: {answer}")
    return identifier


def _done(result: tuple[int, str], what: str) -> str:
    code, out = result
    if code != 0:
        raise NotReady(f"{what}に失敗した（終了{code}）: {out[-2000:]}")
    return out


def double_start(w: World) -> str:
    """同じレーンの担当を、MCPとCLIから同時に起動する。1人だけが動くこと（条件2）。  pyfltr: allow-comment"""
    repository = w.repository()
    item = w.item(repository, "レーンの仕事")
    conversation = w.supervise()
    orchestrator = w.inside(conversation)
    lane = ("--repo", str(repository), "--base-branch", "main", "--lane", "lane-01", "--wi", item)
    out = _done(w.atk("lane", "create", *lane, session=orchestrator), "レーンの作成")
    tree = json.loads(out[out.index("{") : out.rindex("}") + 1])["worktree"]
    host = w.inner_host(conversation)
    other = json.dumps(_launch(tree, result="別の依頼文"))
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        first = pool.submit(host.tool, "start", _launch(tree))
        second = pool.submit(w.atk, "agents", "start", "--arguments", other, session=orchestrator)
        answer, (code, out) = first.result(), second.result()
    lanes = {row["thread"] for row in w.engine("thread") if row["cwd"] == tree}
    running = sorted(lanes & {row["thread"] for row in w.engine("turn")})
    if not running:
        raise NotReady("どちらの経路でも担当が動かなかった")
    if len(running) > 1:
        raise SceneFailed(f"同じレーンの作業ツリーで担当が{len(running)}人動いた: {running}")
    # 起動の失敗を、製品が断ったことと取り違えない。  # pyfltr: allow-comment
    refused = [text for failed, text in ((answer["is_error"], answer["text"]), (code != 0, out)) if failed]
    if len(refused) != 1 or not (running[0] in refused[0] or "起動中か再開中" in refused[0]):
        raise NotReady(f"片方だけが断られた形になっていない: {json.dumps(answer, ensure_ascii=False)[-1000:]} / {out[-1000:]}")
    return "2つ目の起動を断った"


def crash(w: World) -> str:
    """管理サービスと担当のCLIが強制終了した後、待っている委譲元へ中断が届くこと（条件1）。  pyfltr: allow-comment"""
    host = w.host()
    worker = _started(host.tool("start", _launch(w.work)))
    w.kill_all(host)
    began = time.monotonic()
    code, out = w.atk("agents", "wait", session=host.session, seconds=290)
    seconds = time.monotonic() - began
    if worker not in out or "interrupted" not in out:
        raise SceneFailed(f"{seconds:.0f}秒待っても中断が届かない（終了{code}）: {out[-500:]}")
    return f"{seconds:.0f}秒で中断が届いた"


def collected_restart(w: World) -> str:
    """中断の結果を受け取った担当が、管理サービスの入れ替わりの後に動き直さないこと（条件1・2）。  pyfltr: allow-comment"""
    host = w.host()
    worker = _started(host.tool("start", _launch(w.work)))
    until(lambda: [row for row in w.engine("turn") if row["thread"] == worker], 60, "担当のturnの開始")
    w.interrupt_service(host)
    _, out = w.atk("agents", "wait", session=host.session, seconds=290)
    if worker not in out or "interrupted" not in out:
        raise NotReady(f"中断の結果を受け取れない: {out[-1000:]}")
    collected = time.time()
    for _ in range(2):
        host = w.host(host.session)
        host.tool("list", {})
        time.sleep(60)
        if again := [row for row in w.engine("turn") if row["thread"] == worker and row["at"] > collected]:
            raise SceneFailed(f"結果を受け取った担当が{again[0]['at'] - collected:.0f}秒後に動き直した")
        w.interrupt_service(host)
    return "2回入れ替えても動き直さなかった"


def rotation(w: World) -> str:
    """オーケストレーターの2回の交代の後に終わる担当の結果が、今の会話へ1回届くこと（条件1）。  pyfltr: allow-comment"""
    # 正常な終了は最長9分ためてから届くため、すぐ届く約束の「続行できない」結果を使う。  # pyfltr: allow-comment
    blocked = "続行できない区分: owner_input\n続行できない理由: 場面の仕事"
    current = w.supervise()
    worker = _started(w.inner_host(current).tool("start", _launch(w.work, result=blocked)))
    for _ in range(2):
        current = w.rotate(current)
    ended = time.time()
    w.finish(worker)
    time.sleep(20)
    # 結果は、今のturnの区切りで次の入力として渡される。  # pyfltr: allow-comment
    w.finish(current)

    def delivered() -> list[dict[str, Any]]:
        rows = (row for row in w.engine() if row["event"] in {"turn", "steer"} and row["at"] > ended)
        return [row for row in rows if row["thread"] != worker and worker in row["text"]]

    until(delivered, 660, "担当の結果の受け渡し", SceneFailed)
    seconds = delivered()[0]["at"] - ended
    time.sleep(30)
    if len(rows := delivered()) != 1:
        raise SceneFailed(f"同じ結果が{len(rows)}回届いた")
    return f"{seconds:.0f}秒で1回届いた"


def orphaned_item(w: World) -> str:
    """WIを持つ担当が終わった後、そのWIがprocess-loopの「再開」の候補に戻ること（条件3）。  pyfltr: allow-comment"""
    repository = w.repository()
    item = w.item(repository, "持ち主が終わる仕事")
    register = ("config", "repos", "add", str(repository), "--edit", "allow", "--path", str(repository), "--process-loop")
    _done(w.atk(*register), "リポジトリの登録")
    orchestrator = w.inside(w.supervise())
    arguments = json.dumps(_launch(repository))
    out = _done(w.atk("agents", "start", "--arguments", arguments, session=orchestrator), "担当の起動")
    worker = _started(json.loads(out))
    _done(w.atk("wi", "start-processing", item, "--target-repo", str(repository), session=w.inside(worker)), "着手")
    w.finish(worker)
    began = time.monotonic()
    while time.monotonic() - began < 120:
        out = _done(w.atk("wi", "process-loop", "candidates", session=orchestrator), "候補の照会")
        if any(item in line and "再開" in line for line in out.splitlines()):
            return f"{time.monotonic() - began:.0f}秒で再開の候補に戻った"
        time.sleep(10)
    raise SceneFailed(f"120秒たっても、担当の終わったWIが再開の候補に出ない: {out[-500:]}")


def two_hosts(w: World) -> str:
    """片方が送り先と通信できない間に2つのホストが同じWIを変えても、両方の変更が残り、操作が止まらないこと（条件3）。

    pyfltr: allow-comment
    """
    repository = w.repository()
    item = w.item(repository, "2つのホストが変える仕事")
    time.sleep(1.1)  # WIのファイル名は秒の単位で決まる。  # pyfltr: allow-comment
    other = w.item(repository, "無関係な仕事")
    _done(w.atk("wi", "commit"), "WIの送信")
    target = ("--target-repo", str(repository))
    with world(w.plugin, w.root / "peer", shared=w) as peer:
        note = peer.work / "note.md"
        note.write_text("別のホストの補足\n", encoding="utf-8")
        with peer.offline():
            limit = ("--cooldown-until", "2099-01-01T00:00:00+09:00", "--cooldown-reason", "場面の期限")
            _done(peer.atk("wi", "edit", item, *limit, *target), "期限の設定")
            _done(peer.atk("wi", "edit", item, "--append", "--body-file", str(note), *target), "追記")
            _done(w.atk("wi", "start-processing", item, *target, session=str(uuid.uuid4())), "着手")
            _done(w.atk("wi", "commit"), "着手の送信")
        code, sent = peer.atk("wi", "commit")
        if code != 0:
            raise SceneFailed(f"通信が戻っても、変更を送れない: {sent[-1000:]}")
        code, started = peer.atk("wi", "start-processing", other, *target, session=str(uuid.uuid4()))
        if code != 0:
            raise SceneFailed(f"無関係なWIの着手が止まる: {started[-1000:]}")
    shown = w.git("ls-tree", "-r", "--name-only", "main", at=w.remote).splitlines()
    text = w.git("show", f"main:{next(name for name in shown if name.endswith(item))}", at=w.remote)
    if missing := [part for part in ("state: processing", "cooldown_until:", "別のホストの補足") if part not in text]:
        raise SceneFailed(f"送り先のWIに残っていない変更がある: {missing}")
    return "両方の変更が残った"


def load(w: World) -> str:
    """途中経過を送り続ける担当10人で、管理サービスのCPUが0.5コア以下であること（条件4）。  pyfltr: allow-comment

    エンジンの子は除く。担当は1人につき毎秒5件の途中経過を送る。
    """
    host = w.host()
    for _ in range(_WORKERS):
        _started(host.tool("start", _launch(w.work, delta=5)))
    until(lambda: len(w.engine("turn")) >= _WORKERS, 120, "担当10人の開始")
    time.sleep(20)

    def used() -> dict[psutil.Process, float]:
        return {process: sum(process.cpu_times()[:2]) for process in w.services()}

    before, began = used(), time.monotonic()
    time.sleep(_MEASURE_SECONDS)
    after, seconds = used(), time.monotonic() - began
    if not before or before.keys() != after.keys():
        raise NotReady(f"計測の間に管理サービスが入れ替わったか、見つからない: {list(before)} → {list(after)}")
    cores = (sum(after.values()) - sum(before.values())) / seconds
    if cores > CPU_LIMIT:
        raise SceneFailed(f"担当{_WORKERS}人で管理サービスが{cores:.2f}コアを使った（上限{CPU_LIMIT}）")
    return f"担当{_WORKERS}人で{cores:.2f}コア"


SCENES: dict[str, Callable[[World], str]] = {
    scene.__name__.replace("_", "-"): scene
    for scene in (double_start, crash, collected_restart, rotation, orphaned_item, two_hosts, load)
}
