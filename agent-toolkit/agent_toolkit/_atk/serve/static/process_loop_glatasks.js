import {BASE_PATH, interruptedByShutdown, setBusy, textWithIdentifiers} from "./common.js";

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
  try {
    const response = await fetch(`${BASE_PATH}/api/process-loop/glatasks`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: "{}",
    });
    const body = await response.json().catch(() => ({}));
    if (response.ok) setResult(`${body.message}。`, "success");
    else if (interruptedByShutdown(body)) setResult(body.error, "error");
    else setResult(`始められませんでした: ${body.error ?? `HTTP ${response.status}`}。`, "error");
  } catch (error) {
    setResult(`始められませんでした: ${error.message}`, "error");
  } finally {
    sending = false;
    setBusy(button, false);
  }
});
