import {BASE_PATH, PRESS_AGAIN, createReadRecovery, readFailure, recoverRead} from "./common.js";
import {createOperation} from "./operation.js";
import {settleAnswer, writeRequest} from "./write_request.js";

const section = document.getElementById("process-loop-glatasks");
const button = document.getElementById("process-loop-glatasks-button");
const result = document.getElementById("process-loop-glatasks-result");
const operation = createOperation(result, {name: () => button.textContent});
let reading = new AbortController();

export function showGlatasks() {
  reading.abort();
  reading = new AbortController();
  const {signal} = reading;
  void createReadRecovery(signal, async () => {
    try {
      const response = await recoverRead("process-loop", `${BASE_PATH}/api/glatasks/status`, {signal, cache: "no-store"});
      if (!response.ok) return readFailure(response.status) === "temporary";
      const {url, list_name: listName} = await response.json();
      if (!signal.aborted) section.inert = !(url && listName);
      return false;
    } catch {
      return true;
    }
  })();
}

button.addEventListener("click", () => {
  void operation.run(button, onResend => settleAnswer(writeRequest(`${BASE_PATH}/api/process-loop/glatasks`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: "{}",
    onResend,
  }), {action: "取り込みを始められ", check: PRESS_AGAIN}), {done: ({message}) => `${message}。`});
});
