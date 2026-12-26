import typing

import pytest

from agent_toolkit._atk.serve import assets
from agent_toolkit._testing.serve_support import run_node

_HARNESS = """
const settle = () => new Promise(resolve => setImmediate(resolve));
const probes = [];
const sources = [];
const timers = new Set();
let connect;
globalThis.setInterval = () => { const timer = {}; timers.add(timer); return timer; };
globalThis.clearInterval = timer => timers.delete(timer);
globalThis.fetch = () => new Promise((resolve, reject) => {
  probes.push({succeed: () => resolve({ok: true}), refuse: () => resolve({ok: false}), fail: () => reject(new Error("切断"))});
});
globalThis.EventSource = class {
  constructor() { this.open = true; sources.push(this); }
  addEventListener() {}
  close() { this.open = false; }
};
globalThis.self = {
  location: {href: "http://127.0.0.1/static/events_worker.js"},
  addEventListener: (_name, listener) => { connect = listener; },
};
function openTab() {
  const listeners = {};
  const received = [];
  const port = {
    addEventListener: (name, listener) => { listeners[name] = listener; },
    postMessage: ([name]) => received.push(name),
    start() {},
    close() {},
  };
  connect({ports: [port]});
  const send = (...data) => listeners.message({data});
  send("subscribe", "/api/events", 45000, true);
  return {received, close: () => send("close"), vanish: () => listeners.close()};
}
const live = () => ({sources: sources.filter(source => source.open).length, timers: timers.size});
"""


def _run(scenario: str) -> dict[str, typing.Any]:
    return run_node(
        _HARNESS
        + assets.SCRIPTS["events_worker.js"]
        + "\n(async () => {\n"
        + scenario
        + "\n})().then(result => process.stdout.write(JSON.stringify(result)));\n"
    )


@pytest.mark.parametrize("failure", ["fail", "refuse"])
def test_sharing_returns_after_a_temporary_failure(failure: str) -> None:
    result = _run(
        f"""
        const first = openTab();
        probes[0].{failure}();
        await settle();
        const second = openTab();
        probes[1]?.succeed();
        await settle();
        const third = openTab();
        await settle();
        return {{first: first.received, second: second.received, third: third.received, probes: probes.length, ...live()}};
        """
    )
    assert result == {"first": ["unsupported"], "second": [], "third": [], "probes": 2, "sources": 1, "timers": 1}


@pytest.mark.parametrize("ending", ["close", "vanish"])
@pytest.mark.parametrize("answer", ["succeed", "fail"])
def test_a_tab_closed_during_the_check_leaves_nothing(ending: str, answer: str) -> None:
    result = _run(
        f"""
        const tab = openTab();
        tab.{ending}();
        probes[0].{answer}();
        await settle();
        return {{received: tab.received, ...live()}};
        """
    )
    assert result == {"received": [], "sources": 0, "timers": 0}
