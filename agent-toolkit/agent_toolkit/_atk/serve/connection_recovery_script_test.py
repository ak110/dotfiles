from agent_toolkit._atk.serve import assets
from agent_toolkit._testing.serve_support import _module_body, run_node

_STUBS = """
const BASE_PATH = "";
const ENCRYPTED_TRANSPORT = false;
const holdTimings = () => {};
const CustomEvent = class {};
const listeners = [];
const document = {
  visibilityState: "visible", dispatchEvent() {},
  addEventListener: (_name, listener) => { listeners.push(listener); },
};
let sent = 0;
globalThis.fetch = async () => { sent += 1; return new Response("{}"); };
const show = state => { document.visibilityState = state; listeners.forEach(listener => listener()); };
const settle = () => new Promise(resolve => setImmediate(resolve));
"""


def test_returning_to_the_page_keeps_every_hold_until_it_ends() -> None:
    result = run_node(
        _STUBS
        + _module_body(assets.SCRIPTS["connection_recovery.js"])
        + """
(async () => {
  const [first, second] = [Promise.withResolvers(), Promise.withResolvers()];
  await holdConnections(first.promise);
  await holdConnections(second.promise);
  let connected = false;
  void connectionsReady().then(() => { connected = true; });
  const observe = async () => { await settle(); return [sent, connected]; };
  show("hidden");
  show("visible");
  const during = await observe();
  second.resolve();
  const oneLeft = await observe();
  first.resolve();
  await connectionsReady();
  const after = await observe();
  return {during, oneLeft, after};
})().then(result => process.stdout.write(JSON.stringify(result)));
"""
    )
    assert result == {"during": [0, False], "oneLeft": [0, False], "after": [6, True]}
