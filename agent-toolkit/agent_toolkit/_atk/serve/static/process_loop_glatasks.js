import {BASE_PATH, PRESS_AGAIN, RESENDING, setBusy, textWithIdentifiers} from "./common.js";
import {settleAnswer, writeRequest} from "./write_request.js";

const section = document.getElementById("process-loop-glatasks");
const button = document.getElementById("process-loop-glatasks-button");
const result = document.getElementById("process-loop-glatasks-result");
let sending = false;

function setResult(message, tone) {
  result.hidden = !message;
  result.dataset.tone = tone;
  result.setAttribute("role", tone === "error" ? "alert" : "status");
  result.replaceChildren(...textWithIdentifiers(message));
  if (message && document.activeElement === button) result.scrollIntoView({block: "nearest"});
}

export async function showGlatasks() {
  try {
    const response = await fetch(`${BASE_PATH}/api/glatasks/status`, {cache: "no-store"});
    if (!response.ok) return;
    const {url, list_name: listName} = await response.json();
    section.hidden = !(url && listName);
  } catch {
  }
}

button.addEventListener("click", async () => {
  if (sending) return;
  sending = true;
  setBusy(button, true);
  setResult("", "success");
  const {state, payload, message} = await settleAnswer(writeRequest(`${BASE_PATH}/api/process-loop/glatasks`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: "{}",
    onResend: () => setResult(RESENDING, "warning"),
  }), {action: "取り込みを始められ", check: PRESS_AGAIN});
  if (state === "done") setResult(`${payload.message}。`, "success");
  else setResult(message, "error");
  sending = false;
  setBusy(button, false);
});
