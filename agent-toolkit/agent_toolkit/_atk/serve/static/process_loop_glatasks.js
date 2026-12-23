import {BASE_PATH, interruptedByShutdown, setBusy, textWithIdentifiers} from "./common.js";

// 「介入・停止」の「GLATasks連携」。表示中の場所に依らず、公開担当の場所で取り込みを始める。  // pyfltr: allow-comment
const section = document.getElementById("process-loop-glatasks");
const button = document.getElementById("process-loop-glatasks-button");
const result = document.getElementById("process-loop-glatasks-result");
let sending = false;

function setResult(message, tone) {
  result.hidden = !message;
  result.dataset.tone = tone;
  result.setAttribute("role", tone === "error" ? "alert" : "status");
  result.replaceChildren(...textWithIdentifiers(message));
  // pyfltr: allow-comment 低い画面でも読めるよう、ボタンの下に出す結果を見える所まで送る。
  if (message && document.activeElement === button) result.scrollIntoView({block: "nearest"});
}

// pyfltr: allow-comment 連携のURLかリスト名が空の環境では、押しても何も起きないボタンを見せない。読めない時は今の表示を保つ。
export async function showGlatasks() {
  try {
    const response = await fetch(`${BASE_PATH}/api/glatasks/status`, {cache: "no-store"});
    if (!response.ok) return;
    const {url, list_name: listName} = await response.json();
    section.hidden = !(url && listName);
  } catch {
    // pyfltr: allow-comment タブを開き直した時に読み直す。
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
