import typing

import pytest

from agent_toolkit._atk.serve import assets
from agent_toolkit._testing.serve_support import run_node

_HARNESS = """
const sources = [];
const timers = new Set();
let connect;
globalThis.setInterval = () => { const timer = {}; timers.add(timer); return timer; };
globalThis.clearInterval = timer => timers.delete(timer);
globalThis.EventSource = class {
  constructor() { this.open = true; sources.push(this); }
  addEventListener(name, listener) { (this.listeners ??= {})[name] = listener; }
  close() { this.open = false; }
};
globalThis.self = {
  location: {href: "http://127.0.0.1/static/updates_worker.js"},
  addEventListener: (_name, listener) => { connect = listener; },
};
function openTab() {
  const listeners = {};
  const received = [];
  const port = {
    addEventListener: (name, listener) => { listeners[name] = listener; },
    postMessage: ([name, data]) => received.push(data ? `${name}:${data}` : name),
    start() {},
    close() {},
  };
  connect({ports: [port]});
  const send = (...data) => listeners.message({data});
  send("subscribe", ["wi.subscribed", "wi.failed"], 45000);
  return {received, close: () => send("close"), vanish: () => listeners.close()};
}
const live = () => ({sources: sources.filter(source => source.open).length, timers: timers.size});
"""


def _run(scenario: str) -> dict[str, typing.Any]:
    return run_node(
        _HARNESS
        + assets.SCRIPTS["updates_worker.js"]
        + "\n(async () => {\n"
        + scenario
        + "\n})().then(result => process.stdout.write(JSON.stringify(result)));\n"
    )


@pytest.mark.parametrize("ending", ["close", "vanish"])
def test_tabs_share_one_connection_until_the_last_one_ends(ending: str) -> None:
    result = _run(
        f"""
        const first = openTab();
        const second = openTab();
        const both = live();
        first.{ending}();
        const one = live();
        second.{ending}();
        const none = live();
        openTab();
        return {{both, one, none, reopened: live(), created: sources.length}};
        """
    )
    shared = {"sources": 1, "timers": 1}
    assert result == {
        "both": shared,
        "one": shared,
        "none": {"sources": 0, "timers": 0},
        "reopened": shared,
        "created": 2,
    }


def test_a_late_tab_learns_only_the_registered_kinds() -> None:
    result = _run(
        """
        const send = name => sources[0].listeners[name]({data: ""});
        openTab();
        const before = openTab();
        send("wi.subscribed");
        const registered = openTab();
        send("wi.failed");
        const failed = openTab();
        return {before: before.received, registered: registered.received, failed: failed.received};
        """
    )
    assert result == {
        "before": ["wi.subscribed", "wi.failed"],
        "registered": ["available:wi", "wi.failed"],
        "failed": [],
    }
