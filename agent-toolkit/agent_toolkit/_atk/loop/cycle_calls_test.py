"""統括の周期のスレッドが外部の完了を待たないことを、全呼び出し点の列挙で確かめる不変条件の試験。  pyfltr: allow-comment

起動待ち・引き継ぎの会話抽出・killの終了待ちと、周期の中で外部を同期で待つ不具合が続いた。1件ずつ直す代わりに、
`runner`から周期のスレッドで届く外部の呼び出し点（`agent_toolkit._testing.cycle_calls`）を源から列挙し、
次のどれかに当たることを確かめる。それ以外の外部の呼び出しは`jobs.Jobs`の仕事にする。

- 受付: 子を起動するだけで終了を待たない（終了は次の周期以降に観測する）。
- 上限: 待ちの上限が`jobs.CYCLE_CALL_SECONDS`以下。
- 終了時: 周期のループを抜けた後の後始末。
"""

from __future__ import annotations

import inspect
import textwrap
import threading
import time

import pytest

from agent_toolkit._atk.loop import children, jobs
from agent_toolkit._testing import cycle_calls

ALLOWED: dict[tuple[str, str], tuple[str, str]] = {
    ("sessions.Waiter.poll", "subprocess.Popen"): ("受付", "`atk agents wait`を起動するだけで、終了は次の周期のpollで観測する"),
    ("judgment_runs._kill", "process_tree.stop_tree"): ("上限", "期限切れの判断の子の停止"),
    ("runner._Runner._wait", "*.wait"): ("上限", "周期の間の待機。仕事の終了と停止の信号で起きる"),
    ("runner._Runner._finish_effects", "*.wait"): ("上限", "停止を決めた後、残る作用の仕事の終了を待つ間隔"),
    ("sessions.Waiter.close", "process_tree.stop_owned_process"): ("終了時", "ループを抜けた後の待機の子の回収"),
}


def _listing(graph: cycle_calls.Graph) -> str:
    paths = graph.paths()
    return "\n".join(f"{s.target} @{s.function}:{s.line} <- {' > '.join(paths[s.function])}" for s in graph.cycle_sites())


def test_the_cycle_thread_reaches_only_accept_only_or_short_bounded_external_calls() -> None:
    graph = cycle_calls.Graph(cycle_calls.sources())
    found = {(site.function, site.target) for site in graph.cycle_sites()}
    assert found == set(ALLOWED), _listing(graph)
    for site in graph.cycle_sites():
        kind, _reason = ALLOWED[site.function, site.target]
        if kind == "上限":
            bound = graph.bound(site)
            assert isinstance(bound, (int, float)), f"{site}: 上限を読めない"
            assert bound <= jobs.CYCLE_CALL_SECONDS, f"{site}: 上限{bound}秒が周期の上限を超える"


def test_every_child_atk_call_names_its_own_bound() -> None:
    """atkの子の上限は呼び出し点ごとに必須で、既定値で長く待つ呼び出しを作れない。  pyfltr: allow-comment"""
    assert inspect.signature(children.atk).parameters["timeout"].default is inspect.Parameter.empty


@pytest.mark.parametrize(
    ("module", "old", "new", "target"),
    [
        ("runner", "functools.partial(lanes.execute, op, state)", "lambda: lanes.execute(op, state)", None),
        ("runner", "functools.partial(lanes.execute, op, state)", "lanes.execute(op, state)", "process_tree.run_with_timeout"),
        (
            "runner",
            "functools.partial(publications.execute, op, state)",
            "publications.execute(op, state)",
            "process_tree.run_with_timeout",
        ),
        ("runner", "lambda: sessions.gone(current, now)", "sessions.gone(current, now)", "process_tree.run_with_timeout"),
        ("effects", "return _guarded(lambda: _notify(effect, store))", "return _notify(effect, store)", "WebPush"),
        ("runner", 'self.jobs.submit("observe", work, then)', "then(work())", "lease.reconcile"),
    ],
    ids=[
        "仕事のままなら届かない",
        "レーンの操作を周期で実行",
        "公開の操作を周期で実行",
        "会話の照会を周期で実行",
        "通知を周期で実行",
        "観測を周期で実行",
    ],
)
def test_the_listing_catches_an_external_call_moved_onto_the_cycle(module: str, old: str, new: str, target: str | None) -> None:
    """陰性対照: 仕事を周期の中の同期の呼び出しへ戻すと、届く外部の呼び出し点に現れる。  pyfltr: allow-comment"""
    texts = cycle_calls.sources()
    assert texts[module].count(old) == 1, f"{module}に対照の書き換え元が無い: {old}"
    texts[module] = texts[module].replace(old, new)
    found = {site.target for site in cycle_calls.Graph(texts).cycle_sites() if (site.function, site.target) not in ALLOWED}
    assert (target in found) if target else not found, found


def _contract_problems(executor: jobs.Jobs) -> list[str]:
    """`submit`が仕事を待たずに戻り、仕事は別のスレッド、続きは`harvest`を呼んだスレッドで動くか。  pyfltr: allow-comment"""
    problems = []
    gate = threading.Event()
    threads: dict[str, threading.Thread] = {}

    def work() -> int:
        threads["work"] = threading.current_thread()
        gate.wait(2)
        return 1

    def then(value: int) -> None:
        threads["then"] = threading.current_thread()
        assert value == 1

    started = time.monotonic()
    executor.submit("k", work, then)
    if gate.is_set() or time.monotonic() - started > 1.0:
        problems.append("submitが仕事の終わりを待った")
    if threads.get("work") is threading.current_thread():
        problems.append("仕事が受け付けたスレッドで動いた")
    gate.set()

    def harvest() -> None:
        deadline = time.monotonic() + 5
        while not executor.harvest() and time.monotonic() < deadline:
            time.sleep(0.01)

    harvester = threading.Thread(target=harvest)
    harvester.start()
    harvester.join(5)
    if threads.get("then") is not harvester:
        problems.append("続きがharvestを呼んだスレッドで動かなかった")
    return problems


def test_jobs_run_the_work_off_the_submitting_thread_and_the_continuation_on_the_harvesting_thread() -> None:
    """静的検査が周期の外とみなす`Jobs.submit`の`work`の前提を、実物の`Jobs`で確かめる。  pyfltr: allow-comment

    陰性対照として、`submit`が仕事を受け付けたスレッドで同期に動かす版では、同じ確認が落ちることも確かめる。
    """
    assert cycle_calls.OFF_CYCLE["jobs.Jobs.submit"] == (1, "work")
    assert _contract_problems(jobs.Jobs(threading.Event())) == []
    source = textwrap.dedent(inspect.getsource(jobs.Jobs.submit))
    assert source.count("    thread.start()") == 1
    namespace = dict(vars(jobs))
    exec(compile(source.replace("    thread.start()", "    self._run(key, work, then)"), "<対照 submit>", "exec"), namespace)  # noqa: S102  # pylint: disable=exec-used
    synchronous = type("Synchronous", (jobs.Jobs,), {"submit": namespace["submit"]})
    assert _contract_problems(synchronous(threading.Event())) == [
        "submitが仕事の終わりを待った",
        "仕事が受け付けたスレッドで動いた",
    ]


def test_the_bound_check_catches_a_long_wait_on_the_cycle() -> None:
    texts = cycle_calls.sources()
    texts["judgment_runs"] = texts["judgment_runs"].replace("_STOP_SECONDS = 1.0", "_STOP_SECONDS = 30.0")
    graph = cycle_calls.Graph(texts)
    (site,) = [s for s in graph.cycle_sites() if s.target == "process_tree.stop_tree"]
    assert graph.bound(site) == 30.0 > jobs.CYCLE_CALL_SECONDS
