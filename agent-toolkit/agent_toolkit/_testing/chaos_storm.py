"""process-loopと複数の担当を動かしながら、障害と操作を乱数で選んで重ねる場面。  pyfltr: allow-comment

`seed`が同じなら、同じ操作を同じ順と間隔で始める。プロセスの進み方までは再現しないため、破れた時は同じ`seed`を何度か動かす。
見るのは公開のコマンドと偽のエンジンの記録だけである。依頼と伝言には番号を付け、エンジンに届いた回数を数える。
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import json
import random
import re
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

import psutil

from agent_toolkit._testing.chaos_world import NotReady, SceneFailed, World, until

_WORKERS = 4
_EVENTS = 28
_SETTLE_SECONDS = 1200
_UNSENT = "配送できなかった"
_UNSURE = "配送できたか確かめられない"


@dataclasses.dataclass
class _Request:
    """担当へ頼んだ1件。`accepted`は、受け付けた・断られた・応答を見ていないのどれか。  pyfltr: allow-comment"""

    number: int
    worker: str | None
    accepted: bool | None = None
    answer: str = ""


class Storm:
    """1回の場面の記録と操作。  pyfltr: allow-comment"""

    def __init__(self, world: World, seed: int) -> None:
        self.world = world
        self.random = random.Random(seed)
        self.session = str(uuid.uuid4())
        self.began = time.time()
        self.requests: list[_Request] = []
        self.tells: list[tuple[int, bool]] = []
        self.workers: list[str] = []
        self.stopped: dict[str, float] = {}
        self.disturbed: list[tuple[str, float]] = []
        """強制終了か中断をした担当と時刻。その前後に終わったturnの結果は、届くとは限らない。  pyfltr: allow-comment"""
        self.waits: list[tuple[bool, str]] = []
        self.events: list[str] = []
        self.settling = threading.Event()
        self.frozen: dict[str, float] = {}
        self._lock = threading.Lock()
        self._number = 0

    def note(self, text: str) -> None:
        with self._lock:
            self.events.append(f"{time.time() - self.began:6.1f} {text}")

    def _numbered(self) -> int:
        with self._lock:
            self._number += 1
            return self._number

    def _text(self, number: int, seconds: float) -> str:
        plan = {"sleep": round(seconds, 1), "result": f"状態: completed\n結果: R{number}。"}
        return f"依頼{number}。CHAOS{json.dumps(plan, ensure_ascii=False)}"

    def _request(self, worker: str | None) -> _Request:
        request = _Request(self._numbered(), worker)
        with self._lock:
            self.requests.append(request)
        return request

    # ここから、重ねる操作。どれも、途中で止まるか断られることがある。  # pyfltr: allow-comment

    def start(self, seconds: float) -> None:
        request = self._request(None)
        arguments = {"cwd": str(self.world.work), "mode": "delegate", "model_type": "execute"}
        code, out = self._call("start", {**arguments, "prompt": self._text(request.number, seconds)})
        request.accepted, request.answer = code == 0, out
        if code == 0:
            answer = json.loads(out)
            request.worker = answer["session_id"]
            if answer["status"] == "failed":
                # 起動の失敗は呼び出し元へ知らせ済みで、依頼が実行されたかだけが決まらない。  # pyfltr: allow-comment
                request.accepted = None
            with self._lock:
                self.workers.append(str(request.worker))
        self.note(f"起動{request.number}: {request.worker or out[-200:]}")

    def send(self, worker: str, seconds: float, cut: float | None) -> None:
        """追送する。`cut`があれば、その秒数で送る側を強制終了し、同じ配送IDで送り直す。  pyfltr: allow-comment"""
        request = self._request(worker)
        arguments: dict[str, Any] = {"session_id": worker, "prompt": self._text(request.number, seconds)}
        if cut is not None:
            arguments["delivery_id"] = str(uuid.uuid4())
            self._call("send-message", arguments, cut)
        code, out = self._call("send-message", arguments)
        request.answer = out
        # 成否を確定できない失敗は、受け付けたとも断ったとも扱わない。  # pyfltr: allow-comment
        refused = "delivery_class: rejected" in out or "delivery_class: resendable" in out
        request.accepted = True if code == 0 and not _undelivered(out) else False if refused else None
        self.note(f"追送{request.number}（{worker[-4:]}、切断{cut}）: 終了{code} {out[-160:]!r}")

    def finish(self, worker: str) -> None:
        (self.world.faults / f"end-{worker}").touch()

    def interrupt(self, worker: str, *, stop: bool) -> None:
        self._disturb(worker)
        code, out = self._call("kill", {"session_id": worker, "stop": stop, "timeout": 60})
        self._disturb(worker)
        if stop and code == 0:
            self.stopped[worker] = time.time()
        self.note(f"中断（{worker[-4:]}、破棄{stop}）: 終了{code} {out[-160:]!r}")

    def kill(self, worker: str, part: str) -> None:
        """担当のrunnerかエンジンを、後始末の機会を与えずに止める。  pyfltr: allow-comment"""
        self._disturb(worker)
        found = self._processes(worker, part)
        for process in found:
            with contextlib.suppress(psutil.Error):
                process.kill()
        if found and (since := self.frozen.get(worker)) is not None:
            # 止まっている間に強制終了したrunnerは、止まった時から何も書いていない。  # pyfltr: allow-comment
            self._disturb(worker, since)
        self.note(f"強制終了（{worker[-4:]}、{part}）: {len(found)}個")

    def freeze(self, worker: str, seconds: float) -> None:
        """混み合ったホストの代わりに、担当のrunnerだけを止めて動かす。  pyfltr: allow-comment"""
        found = self._processes(worker, "runner")
        self.frozen[worker] = time.time()
        for process, number in ((process, number) for number in (signal.SIGSTOP, signal.SIGCONT) for process in found):
            if number == signal.SIGCONT and process == found[0]:
                time.sleep(seconds)
            with contextlib.suppress(psutil.Error):
                process.send_signal(number)
        self.frozen.pop(worker, None)
        self.note(f"停止と再開（{worker[-4:]}、{seconds:.0f}秒）")

    def kill_steward(self) -> None:
        found = [process for process in self.world.runners() if "steward" in " ".join(_command(process))]
        for process in found:
            with contextlib.suppress(psutil.Error):
                process.kill()
        self.note(f"常駐の強制終了: {len(found)}個")

    def fault(self, method: str, kind: str, seconds: float) -> None:
        path = self.world.faults / method.replace("/", "-")
        path.write_text(kind, encoding="utf-8")
        time.sleep(seconds)
        path.unlink(missing_ok=True)
        self.note(f"エンジンの障害（{method}、{kind}、{seconds:.0f}秒）")

    def tell(self) -> None:
        number = self._numbered()
        code, out = self.world.atk("wi", "process-loop", "tell", "--note", f"伝言{number}。", seconds=240)
        self.tells.append((number, code == 0))
        self.note(f"伝言{number}: 終了{code} {out[-120:]!r}")

    def restart_supervisor(self) -> None:
        self.world.restart_supervisor()
        self.note("スーパーバイザーの強制終了と起動")

    def rotate(self) -> None:
        note = self.world.work / f"handoff-{self._numbered()}.md"
        note.write_text("# 引き継ぎ\n\n続きを行う。\n", encoding="utf-8")
        current = self.world.orchestrators()[-1]
        try:
            session = self.world.inside(current)
        except psutil.Error:
            self.note("交代の申し出: オーケストレーターが動いていない")
            return
        code, out = self.world.atk("wi", "process-loop", "handoff", "--file", str(note), session=session)
        self.finish(current)
        self.note(f"交代の申し出（{current[-4:]}）: 終了{code} {out[-120:]!r}")

    # ここまで。  # pyfltr: allow-comment

    def _call(self, name: str, arguments: Mapping[str, Any], seconds: float = 330) -> tuple[int, str]:
        document = json.dumps(arguments, ensure_ascii=False)
        return self.world.atk("agents", name, "--arguments", document, session=self.session, seconds=seconds)

    def _disturb(self, worker: str, at: float | None = None) -> None:
        with self._lock:
            self.disturbed.append((worker, time.time() if at is None else at))

    def _processes(self, worker: str, part: str) -> list[psutil.Process]:
        name = "agent_toolkit._agents_server.runner" if part == "runner" else "app-server"
        found = []
        for process in self.world.processes():
            command = _command(process)
            with contextlib.suppress(psutil.Error):
                if name in command and (worker in command or process.environ().get("AGENT_TOOLKIT_RUNNER_AGENT") == worker):
                    found.append(process)
        return found

    def wait_loop(self) -> None:
        """結果を受け取り続ける。場面の途中は、待機をときどき強制終了する。  pyfltr: allow-comment"""
        source = random.Random(self.random.random())
        while not self.settling.is_set():
            process = self.world.spawn("agents", "wait", session=self.session)
            limit = source.choice((3, 10, 40, 40))
            try:
                out, _ = process.communicate(timeout=limit)
                self.waits.append((False, out))
            except subprocess.TimeoutExpired:
                process.kill()
                out, _ = process.communicate()
                self.waits.append((True, out))
            time.sleep(1)

    def settle(self) -> None:
        """障害を外し、残る仕事と結果がなくなるまで進める。  pyfltr: allow-comment"""
        deadline = time.monotonic() + _SETTLE_SECONDS
        while True:
            code, out = self.world.atk("agents", "wait", session=self.session, seconds=60)
            self.waits.append((code == -1, out))
            if code == 10:
                return
            if time.monotonic() > deadline:
                listing = self.world.atk("agents", "list", session=self.session)[1]
                raise SceneFailed(f"{_SETTLE_SECONDS}秒待っても終わらない担当がある: {listing[-1500:]}")


def _command(process: psutil.Process) -> list[str]:
    try:
        return process.cmdline()
    except psutil.Error:
        return []


def _undelivered(out: str) -> bool:
    return any(f'"{name}"' in out for name in ("reply_failed", "reply_ambiguous", "reply_handoff_required"))


def _event(storm: Storm) -> tuple[Callable[..., None], tuple[Any, ...], dict[str, Any]]:
    """次に重ねる操作を1つ選ぶ。  pyfltr: allow-comment"""
    source = storm.random
    worker = source.choice(storm.workers)
    names = ("send", "cut", "finish", "interrupt", "stop", "start", "runner", "engine", "freeze", "steward", "fault")
    loop = ("tell", "supervisor", "rotate", "orchestrator")
    name = source.choices((*names, *loop), weights=(6, 3, 3, 2, 1, 2, 4, 2, 3, 1, 3, 3, 1, 1, 1))[0]
    seconds = source.uniform(1, 25)
    match name:
        case "send" | "cut":
            return storm.send, (worker, seconds, source.uniform(0.5, 6) if name == "cut" else None), {}
        case "finish":
            return storm.finish, (worker,), {}
        case "interrupt" | "stop":
            return storm.interrupt, (worker,), {"stop": name == "stop"}
        case "start":
            return storm.start, (seconds,), {}
        case "runner" | "engine":
            return storm.kill, (worker, name), {}
        case "freeze":
            return storm.freeze, (worker, source.uniform(3, 45)), {}
        case "steward":
            return storm.kill_steward, (), {}
        case "fault":
            method = source.choice(("turn/start", "turn/steer", "thread/start", "thread/resume", "initialize"))
            return storm.fault, (method, source.choice(("fail", "hang", "exit")), source.uniform(2, 12)), {}
        case "tell":
            return storm.tell, (), {}
        case "supervisor":
            return storm.restart_supervisor, (), {}
        case "rotate":
            return storm.rotate, (), {}
        case _:
            return storm.kill, (storm.world.orchestrators()[-1], "runner"), {}


def storm(world: World, seed: int) -> str:
    """障害と操作を重ねた後、依頼・結果・伝言・着手済みのWIが失われず、二重にもならないこと。  pyfltr: allow-comment"""
    current = Storm(world, seed)
    repository = world.repository()
    item = world.item(repository, "持ち主が終わる仕事")
    register = ("config", "repos", "add", str(repository), "--edit", "allow", "--path", str(repository), "--process-loop")
    if (result := world.atk(*register))[0] != 0:
        raise NotReady(f"リポジトリを登録できない: {result[1][-1000:]}")
    first = world.supervise()
    # 以後のオーケストレーターと、落ちた後の続きは、短いturnで終わらせる。  # pyfltr: allow-comment
    (world.faults / "plan").write_text('{"sleep": 8}', encoding="utf-8")
    owner = _owner(world, repository, item, first)
    try:
        with concurrent.futures.ThreadPoolExecutor(24) as pool:
            tasks = [pool.submit(current.start, current.random.uniform(5, 30)) for _ in range(_WORKERS)]
            concurrent.futures.wait(tasks)
            if not current.workers:
                raise NotReady(f"担当を起動できない: {current.events}")
            current.kill(owner, "runner")
            waiting = pool.submit(current.wait_loop)
            for _ in range(_EVENTS):
                operation, values, options = _event(current)
                tasks.append(pool.submit(operation, *values, **options))
                time.sleep(current.random.choice((0, 0.3, 2, 6)))
            concurrent.futures.wait(tasks)
            current.settling.set()
            waiting.result()
        for task in tasks:
            task.result()
        current.settle()
        _check(current, repository, item, owner)
    except (SceneFailed, NotReady) as error:
        error.add_note("\n".join(current.events))
        raise
    finally:
        (world.logs / "storm.txt").write_text("\n".join(current.events), encoding="utf-8")
    return f"依頼{len(current.requests)}件、伝言{len(current.tells)}件、操作{_EVENTS}個"


def _owner(world: World, repository: Any, item: str, orchestrator: str) -> str:
    """オーケストレーターの担当にWIを持たせ、そのIDを返す。  pyfltr: allow-comment"""
    plan = {"sleep": 20, "result": "続行できない区分: owner_input\n続行できない理由: 場面の仕事"}
    arguments = {"cwd": str(repository), "mode": "delegate", "model_type": "execute"}
    arguments["prompt"] = f"CHAOS{json.dumps(plan, ensure_ascii=False)} WIの仕事"
    code, out = world.atk("agents", "start", "--arguments", json.dumps(arguments), session=world.inside(orchestrator))
    if code != 0:
        raise NotReady(f"WIの担当を起動できない: {out[-1000:]}")
    worker = json.loads(out)["session_id"]
    code, out = world.atk("wi", "start-processing", item, "--target-repo", str(repository), session=world.inside(worker))
    if code != 0:
        raise NotReady(f"WIに着手できない: {out[-1000:]}")
    return worker


def _check(current: Storm, repository: Any, item: str, owner: str) -> None:
    problems = [*_request_problems(current), *_result_problems(current), *_process_problems(current)]
    problems += _loop_problems(current, item, owner)
    if problems:
        raise SceneFailed("\n".join(problems))


def _inputs(world: World) -> list[dict[str, Any]]:
    return [row for row in world.engine() if row["event"] in {"turn", "steer"}]


def _request_problems(current: Storm) -> list[str]:
    inputs = _inputs(current.world)
    outputs = "\n".join(out for _, out in current.waits)
    problems = []
    for request in current.requests:
        marker = f"依頼{request.number}。"
        count = sum(marker in row["text"] for row in inputs)
        told = any(word in outputs and marker in outputs for word in (_UNSENT, _UNSURE))
        ended = request.worker in current.stopped
        if count > 1:
            problems.append(f"{marker}が{count}回実行された（{request.worker}）")
        elif count == 1 and request.accepted is False:
            problems.append(f"{marker}は断られたのに実行された（{request.worker}）: {request.answer[-300:]}")
        elif count == 0 and request.accepted and not told and not ended:
            problems.append(f"{marker}は受け付けたのに実行されず、知らせもない（{request.worker}）: {request.answer[-300:]}")
    for worker, at in current.stopped.items():
        after = [request for request in current.requests if request.worker == worker]
        late = [row for row in current.world.turns(worker) if row["at"] > at + 1]
        if late and not any(f"依頼{request.number}。" in row["text"] for row in late for request in after):
            problems.append(f"破棄した担当が動き直した（{worker}）: {late}")
    return problems


def _result_problems(current: Storm) -> list[str]:
    problems = []
    ends = {row["turn"]: row for row in current.world.engine("turn-end")}
    whole = [out for cut, out in current.waits if not cut]
    cut_short = "\n".join(out for cut, out in current.waits if cut)
    for row in current.world.engine("turn"):
        if row["worker"] not in current.workers or (found := re.findall(r"依頼(\d+)。CHAOS", row["text"])) == []:
            continue
        mark = f"R{found[-1]}。"
        count = sum(out.count(mark) for out in whole)
        answered = any(mark in request.answer for request in current.requests)
        if count > 1 and mark not in cut_short:
            problems.append(f"結果{mark}が{count}回届いた（{row['worker']}）")
        end = ends.get(row["turn"])
        calm = end is not None and not any(
            worker == row["worker"] and -90 < at - end["at"] < 30 for worker, at in current.disturbed
        )
        if calm and end["status"] == "completed" and not (count or answered or mark in cut_short):
            problems.append(f"終わったturnの結果{mark}が届かない（{row['worker']}）")
    return problems


def _process_problems(current: Storm) -> list[str]:
    def left() -> list[str]:
        return [worker for worker in current.workers if current._processes(worker, "engine")]

    try:
        until(lambda: not left(), 60, "担当のエンジンの終了")
    except NotReady:
        return [f"終わった担当のエンジンが残る: {left()}"]
    return []


def _loop_texts(current: Storm) -> list[str]:
    return [row["text"] for row in _inputs(current.world) if row["worker"] not in current.workers]


def _loop_problems(current: Storm, item: str, owner: str) -> list[str]:
    world = current.world
    problems = []

    def missing() -> list[int]:
        texts = _loop_texts(current)
        return [number for number, sent in current.tells if sent and not any(f"伝言{number}。" in text for text in texts)]

    def end_missing() -> bool:
        # 起動の依頼に載る担当の一覧と取り違えないよう、知らせの文で探す。  # pyfltr: allow-comment
        return not any(f"担当 {owner} のturnが終わった" in text for text in _loop_texts(current))

    try:
        until(lambda: not missing() and not end_missing(), 660, "伝言と担当の終わり")
    except NotReady:
        if lost := missing():
            problems.append(f"受け付けた伝言がオーケストレーターに届かない: {lost}")
        if end_missing():
            ended = [row for row in world.engine("turn-end") if row["worker"] == owner]
            problems.append(f"オーケストレーターの担当の終わりが届かない（{owner}）: {ended}")
    rows = [row for row in _inputs(world) if row["worker"] not in current.workers]
    for number, _ in current.tells:
        # 前任へ届けた伝言を後任へ示す案内は、設計どおりの引き継ぎなので数えない。  # pyfltr: allow-comment
        item_line = re.compile(rf"^- \[msg-[^\]]+\].*伝言{number}。", re.MULTILINE)
        if len(found := [row for row in rows if item_line.search(row["text"])]) > 1:
            told = [f"{row['worker'][-4:]} {row['at'] - current.began:.0f}秒" for row in found]
            problems.append(f"伝言{number}が{len(found)}回届いた: {told}")
    out = world.atk("wi", "process-loop", "candidates")[1]
    if not any(item in line and "再開" in line for line in out.splitlines()):
        problems.append(f"持ち主のいないWIが再開の候補に出ない: {out[-600:]}")
    return problems
