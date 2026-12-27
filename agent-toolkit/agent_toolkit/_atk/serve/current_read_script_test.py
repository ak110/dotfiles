import typing

import pytest

from agent_toolkit._atk.serve import assets
from agent_toolkit._testing.serve_support import _module_body, run_node

_HARNESS = """
const errors = new Map();
const retries = new Map();
function setUpdateError(_screen, key) { errors.delete(key); retries.delete(key); }
function recordUpdateSuccess(screen, key) { setUpdateError(screen, key); }
function setDisplayedReadError(_screen, key, message, retry) { errors.set(key, message); retries.set(key, retry); }
function readFailure(status) { return status === 404 ? "missing" : status === 403 ? "restricted" : "temporary"; }

const settle = () => new Promise(resolve => setImmediate(resolve));
const requests = [];
const shown = [];
const events = [];
const scroller = {
  scrollTop: 0, height: 1000, listeners: [],
  addEventListener(_name, listener) { this.listeners.push(listener); },
  getClientRects: () => [{}],
};
// 低い内容では、実際の画面と同じく位置が切り詰められる。
function contentHeight(height) {
  scroller.height = height;
  scroller.scrollTop = Math.min(scroller.scrollTop, height);
}
const place = Object.getOwnPropertyDescriptor(scroller, "scrollTop");
let top = place.value;
Object.defineProperty(scroller, "scrollTop", {get: () => top, set: value => { top = Math.min(value, scroller.height); }});
function scrollByReader(position) {
  scroller.scrollTop = position;
  scroller.listeners.forEach(listener => listener());
}
let paused = false;
const marks = [];
function showKeptLoading(label) {
  const mark = {label, remove() { marks.splice(marks.indexOf(mark), 1); }};
  marks.push(mark);
  return mark;
}
const markCounts = async steps => {
  const counts = [];
  for (const step of steps) {
    await step();
    counts.push(marks.length);
  }
  return counts;
};
const spec = {
  screen: "test", key: "body", message: "取得できません。",
  read: (target, {signal, options}) => {
    const {promise, resolve, reject} = Promise.withResolvers();
    signal.addEventListener("abort", () => reject(new Error("中止")));
    const refuse = status => reject(Object.assign(new Error("失敗"), {status}));
    requests.push({target, options, signal, answer: resolve, refuse});
    return promise;
  },
  identity: value => value,
  show: value => { shown.push(value); },
  unchanged: value => { events.push(`同じ:${value}`); },
  refuse: error => { events.push(`拒否:${error.status}`); },
  paused: () => paused,
};
const answer = async (index, value) => { requests[index].answer(value); await settle(); };
const refuse = async (index, status) => { requests[index].refuse(status); await settle(); };
const targets = () => requests.map(request => request.target);
"""


def _run(scenario: str) -> dict[str, typing.Any]:
    script = (
        _HARNESS
        + _module_body(assets.SCRIPTS["current_read.js"])
        + "\n(async () => {\n"
        + scenario
        + "\n})().then(result => process.stdout.write(JSON.stringify(result)));\n"
    )
    return run_node(script)


_SCENARIOS: dict[str, tuple[str, dict[str, typing.Any]]] = {
    "読んでいる間の通知と再取得は、表示した後の1回にまとめる": (
        """
        const read = createCurrentRead(spec);
        const opened = read.open("A");
        const notified = read.refresh({trigger: "sse"});
        const pressed = read.refresh({force: true});
        const during = requests.length;
        await answer(0, "変更前");
        const afterFirst = [...shown];
        await answer(1, "変更後");
        return {during, afterFirst, shown, count: requests.length, options: requests[1].options,
          outcomes: (await Promise.all([opened, notified, pressed])).map(item => item.outcome)};
        """,
        {
            "during": 1,
            "afterFirst": ["変更前"],
            "shown": ["変更前", "変更後"],
            "count": 2,
            "options": {"trigger": "sse", "force": True},
            "outcomes": ["ok", "ok", "ok"],
        },
    ),
    "読み直しの途中に届いた通知も捨てない": (
        """
        const read = createCurrentRead(spec);
        void read.open("A");
        await answer(0, "1");
        for (const value of ["2", "3"]) {
          void read.refresh();
          void read.refresh();
          await answer(requests.length - 1, value);
        }
        await answer(requests.length - 1, "4");
        return {shown, reading: read.reading};
        """,
        {"shown": ["1", "2", "3", "4"], "reading": False},
    ),
    "対象が替わった後の応答と失敗は使わない": (
        """
        const read = createCurrentRead({...spec, read: (target, context) => {
          // 中止を無視して届く応答でも使わないことを確かめる。
          return spec.read(target, {...context, signal: new AbortController().signal});
        }});
        const first = read.open("A");
        const queued = read.refresh();
        const second = read.open("B");
        await answer(0, "Aの内容");
        await answer(1, "Bの内容");
        const third = read.refresh();
        void read.open("C");
        await refuse(2, 403);
        await answer(3, "Cの内容");
        return {shown, events, errors: [...errors], targets: targets(),
          outcomes: (await Promise.all([first, queued, second, third])).map(item => item.outcome)};
        """,
        {
            "shown": ["Bの内容", "Cの内容"],
            "events": [],
            "errors": [],
            "targets": ["A", "B", "B", "C"],
            "outcomes": ["superseded", "superseded", "ok", "superseded"],
        },
    ),
    "対象を替えると前の取得を中止し、前の失敗を消す": (
        """
        const read = createCurrentRead(spec);
        void read.open("A");
        await refuse(0, 503);
        const failed = [...errors.values()];
        const retry = retries.get("body")();
        void read.open("B");
        const aborted = requests[1].signal.aborted;
        const cleared = errors.size;
        void read.leave();
        return {failed, aborted, cleared, retried: (await retry).outcome, target: read.target ?? null};
        """,
        {"failed": ["取得できません。"], "aborted": True, "cleared": 0, "retried": "superseded", "target": None},
    ),
    "同じ対象を開き直すと、前の応答を使わずに読む": (
        """
        const read = createCurrentRead(spec);
        void read.open("A");
        const {visit} = read;
        void read.open("A");
        await answer(0, "前の応答");
        await answer(1, "後の応答");
        return {shown, before: read.isCurrent(visit), now: read.isCurrent(read.visit)};
        """,
        {"shown": ["後の応答"], "before": False, "now": True},
    ),
    "内容が同じ応答でも、前の失敗を消す": (
        """
        const read = createCurrentRead(spec);
        void read.open("A");
        await answer(0, "内容");
        void read.refresh();
        await refuse(1, 503);
        const failed = errors.size;
        void retries.get("body")();
        await answer(2, "内容");
        return {failed, errors: errors.size, shown, events};
        """,
        {"failed": 1, "errors": 0, "shown": ["内容"], "events": ["同じ:内容"]},
    ),
    "拒否された後は、同じ内容でも表示し直す": (
        """
        const read = createCurrentRead(spec);
        void read.open("A");
        await answer(0, "内容");
        void read.refresh();
        await refuse(1, 403);
        void read.refresh();
        await answer(2, "内容");
        return {shown, events, errors: errors.size};
        """,
        {"shown": ["内容", "内容"], "events": ["拒否:403"], "errors": 0},
    ),
    "応答に含まれる失敗は、内容を表示した後に知らせる": (
        """
        const read = createCurrentRead({...spec, problem: value => value === "一部" ? new Error("一部の失敗") : null});
        void read.open("A");
        await answer(0, "一部");
        const failed = errors.size;
        void retries.get("body")();
        await answer(1, "全部");
        return {shown, failed, errors: errors.size};
        """,
        {"shown": ["一部", "全部"], "failed": 1, "errors": 0},
    ),
    "描き直す直前の読み位置を保ち、低い内容の後にも戻す": (
        """
        const read = createCurrentRead({...spec, scroller: () => scroller,
          show: value => { shown.push(value); contentHeight(0); scroller.height = 1000; },
          refuse: () => { contentHeight(10); }});
        void read.open("A");
        await answer(0, "1");
        scrollByReader(300);
        void read.refresh();
        scrollByReader(400);
        await answer(1, "2");
        const redrawn = scroller.scrollTop;
        void read.refresh();
        await refuse(2, 403);
        const refused = scroller.scrollTop;
        void read.refresh();
        await answer(3, "3");
        return {redrawn, refused, recovered: scroller.scrollTop};
        """,
        {"redrawn": 400, "refused": 10, "recovered": 400},
    ),
    "低い内容の間に読者が動かしたら、その位置から続ける": (
        """
        const read = createCurrentRead({...spec, scroller: () => scroller, show: () => { scroller.height = 1000; },
          refuse: () => { contentHeight(100); }});
        void read.open("A");
        await answer(0, "1");
        scrollByReader(300);
        void read.refresh();
        await refuse(1, 403);
        scrollByReader(20);
        void read.refresh();
        await answer(2, "2");
        return {recovered: scroller.scrollTop};
        """,
        {"recovered": 20},
    ),
    "続く描画の間も読み直し、同じ内容なら描画を続ける": (
        """
        const drawings = [];
        const read = createCurrentRead({...spec, show: (value, {isCurrent}) => {
          const drawing = {value, isCurrent, ...Promise.withResolvers()};
          drawings.push(drawing);
          return drawing.promise;
        }});
        const opened = read.open("A");
        await answer(0, "図1");
        void read.refresh();
        await answer(1, "図1");
        const continued = drawings[0].isCurrent();
        void read.refresh();
        await answer(2, "図2");
        const replaced = [drawings[0].isCurrent(), drawings[1].isCurrent()];
        drawings[0].resolve();
        return {continued, replaced, count: drawings.length, outcome: (await opened).outcome};
        """,
        {"continued": True, "replaced": [False, True], "count": 2, "outcome": "superseded"},
    ),
    "操作の送信中は読み直しを控え、進行中の応答も使わない": (
        """
        const read = createCurrentRead(spec);
        void read.open("A");
        await answer(0, "操作の前");
        void read.refresh();
        paused = true;
        await answer(1, "操作の途中");
        await read.refresh();
        const waiting = read.pending;
        paused = false;
        const taken = [read.takePending(), read.takePending()];
        return {shown, waiting, taken, count: requests.length};
        """,
        {"shown": ["操作の前"], "waiting": True, "taken": [True, False], "count": 2},
    ),
    "変更より前に始めた応答は使わずに読み直す": (
        """
        const read = createCurrentRead(spec);
        void read.open("A");
        await answer(0, "操作の前");
        const reload = read.refresh();
        read.outdate();
        read.displayed("操作の結果");
        await answer(1, "操作の前の続き");
        await answer(2, "操作の結果");
        return {shown, events, outcome: (await reload).outcome};
        """,
        {"shown": ["操作の前"], "events": ["同じ:操作の結果"], "outcome": "ok"},
    ),
    "読まずに対象を替えても、控えた読み直しを残す": (
        """
        const read = createCurrentRead(spec);
        void read.open("A");
        await answer(0, "A");
        paused = true;
        await read.refresh();
        read.adopt("B");
        read.displayed("B");
        paused = false;
        const pending = read.takePending();
        void read.refresh();
        await answer(1, "Bの変更");
        return {pending, shown, targets: targets()};
        """,
        {"pending": True, "shown": ["A", "Bの変更"], "targets": ["A", "B"]},
    ),
    "まだ読み終えていない応答では、前の失敗と内容を残す": (
        """
        const read = createCurrentRead({...spec, notYetRead: value => value === null});
        const opened = read.open("A");
        await refuse(0, 503);
        void retries.get("body")();
        await answer(1, null);
        const failed = errors.size;
        void read.refresh();
        await answer(2, "内容");
        const recovered = errors.size;
        const waiting = read.refresh();
        await answer(3, null);
        return {failed, recovered, shown, opened: (await opened).outcome, waiting: (await waiting).outcome};
        """,
        {"failed": 1, "recovered": 0, "shown": ["内容"], "opened": "error", "waiting": "waiting"},
    ),
    "前回の内容の印は、内容か失敗を知らせるまで残す": (
        """
        const quiet = error => { events.push(error.status); return error.status !== 503; };
        const kept = {...spec, key: undefined, kept: true, keptLoading: () => ["取得中"], refuse: quiet,
          notYetRead: value => value === null,
          read: (target, context) => context.kept ? "前回" : spec.read(target, context)};
        const read = createCurrentRead(kept);
        const recovered = await markCounts([
          async () => { void read.open("A"); await settle(); },
          () => answer(0, null),
          () => { void read.refresh(); return refuse(1, 503); },
          () => { void read.refresh(); return answer(2, null); },
          () => { void read.refresh(); return answer(3, "今回"); },
        ]);
        const refused = createCurrentRead(kept);
        const told = await markCounts([
          async () => { void refused.open("A"); await settle(); },
          () => answer(4, null),
          () => { void refused.refresh(); return refuse(5, 403); },
        ]);
        const left = createCurrentRead(kept);
        const leaving = await markCounts([
          async () => { void left.open("A"); await settle(); },
          () => answer(6, null),
          () => left.leave(),
        ]);
        return {recovered, told, leaving, events};
        """,
        {"recovered": [1, 1, 1, 1, 0], "told": [1, 1, 0], "leaving": [1, 1, 0], "events": [503, 403]},
    ),
    "読み終えるのを待つ時は、求められた読み直しも待つ": (
        """
        const read = createCurrentRead(spec);
        void read.open("A");
        void read.refresh();
        let finished = false;
        const waiting = read.settled().then(() => { finished = true; });
        await refuse(0, 503);
        const early = finished;
        await answer(1, "内容");
        await waiting;
        return {early, shown, errors: errors.size};
        """,
        {"early": False, "shown": ["内容"], "errors": 0},
    ),
}


@pytest.mark.parametrize("name", _SCENARIOS)
def test_read_follows_the_shared_rules(name: str) -> None:
    scenario, expected = _SCENARIOS[name]
    assert _run(scenario) == expected
