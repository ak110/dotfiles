import {BASE_PATH, PRESS_AGAIN} from "./common.js";
import {createOperation} from "./operation.js";
import {settleAnswer, writeRequest} from "./write_request.js";

const section = document.getElementById("process-loop-glatasks");
const button = document.getElementById("process-loop-glatasks-button");
const result = document.getElementById("process-loop-glatasks-result");
const operation = createOperation(result, {name: () => button.textContent});
let request = 0;
let shown = 0;

export async function showGlatasks() {
  const current = ++request;
  try {
    const response = await fetch(`${BASE_PATH}/api/glatasks/status`, {cache: "no-store"});
    if (!response.ok) return;
    const {url, list_name: listName} = await response.json();
    if (current < shown) return;
    shown = current;
    section.inert = !(url && listName);
  } catch {
  }
}

button.addEventListener("click", () => {
  void operation.run(button, onResend => settleAnswer(writeRequest(`${BASE_PATH}/api/process-loop/glatasks`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: "{}",
    onResend,
  }), {action: "取り込みを始められ", check: PRESS_AGAIN}), {done: ({message}) => `${message}。`});
});
