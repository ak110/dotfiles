import {BASE_PATH, interruptedByShutdown, requireAnswer, setBusy, textWithIdentifiers, unansweredText} from "./common.js";
import {writeRequest} from "./write_request.js";
import {closeDialog, openDialog} from "./wi_feedback.js";

// 「介入・停止」の欄の終了待ちの操作。表示中の場所だけを、新しい仕事を受け付けずに仕上げてから止まる状態にする。  // pyfltr: allow-comment
const section = document.getElementById("process-loop-drain");
const placeText = document.getElementById("process-loop-drain-place");
const button = document.getElementById("process-loop-drain-button");
const result = document.getElementById("process-loop-drain-result");
const dialog = document.getElementById("process-loop-drain-dialog");
const form = document.getElementById("process-loop-drain-form");
const target = document.getElementById("process-loop-drain-target");
const publisher = document.getElementById("process-loop-drain-publisher");
const alertText = document.getElementById("process-loop-drain-alert");
const submit = document.getElementById("process-loop-drain-submit");
const closeButtons = ["process-loop-drain-close", "process-loop-drain-cancel"].map(id => document.getElementById(id));

// pyfltr: allow-comment 表示中の場所。場所の切り替えを待つ間と、動いている場所が無い時はnull。
let place = null;
let status = null;
// pyfltr: allow-comment 確認を開いた時の場所。開いている間に表示する場所が替わっても、確認に示した場所へ送る。
let confirmed = null;
let sending = false;

function show() {
  const usable = place !== null && status !== null && status.host === place.host && status.running;
  section.hidden = !usable;
  if (!usable) return;
  placeText.replaceChildren(...textWithIdentifiers(place.label));
  placeText.className = place.name ? "visually-hidden" : "";
  button.textContent = status.drain ? "受け付けを再開" : "受け付けを止めて、終わったら停止";
}

function setResult(message, tone) {
  result.hidden = !message;
  if (tone) result.dataset.tone = tone;
  result.setAttribute("role", tone === "error" ? "alert" : "status");
  result.replaceChildren(...textWithIdentifiers(message));
  // pyfltr: allow-comment 低い画面でも読めるよう、ボタンの下に出す結果を見える所まで送る。
  if (message && document.activeElement === button) result.scrollIntoView({block: "nearest"});
}

function setSending(busy) {
  sending = busy;
  setBusy(button, busy);
  setBusy(submit, busy);
  for (const element of closeButtons) element.disabled = busy;
}

async function send(host, action, failure, done) {
  if (sending) return null;
  setSending(true);
  try {
    const response = requireAnswer(await writeRequest(`${BASE_PATH}/api/process-loop/drain`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({place: host, action}),
    }));
    const body = await response.json().catch(() => ({}));
    if (response.ok) return {message: body.message};
    return {error: interruptedByShutdown(body) ? body.error : `${failure}: ${body.error ?? `HTTP ${response.status}`}`};
  } catch {
    return {error: unansweredText(done, "この画面で今の状態を確かめてから、必要ならもう一度押してください。")};
  } finally {
    setSending(false);
  }
}

function changed() {
  document.dispatchEvent(new CustomEvent("atk-observation", {detail: {kind: "loop-status"}}));
}

button.addEventListener("click", async () => {
  if (sending) return;
  setResult("");
  if (status.drain) {
    const {label, host} = place;
    const outcome = await send(host, "resume", `${label}の受け付けを再開できませんでした`, `${label}の受け付けを再開できた`);
    if (outcome === null) return;
    if (outcome.error) setResult(outcome.error, "error");
    else setResult(`${label}の受け付けを再開しました。`, "success");
    changed();
    return;
  }
  confirmed = place;
  target.replaceChildren(...textWithIdentifiers(place.label));
  const repos = status.publishes ?? [];
  publisher.hidden = !repos.length;
  publisher.replaceChildren(...textWithIdentifiers(
    `この場所は${repos.length}件のリポジトリの公開担当です（${repos.join("、")}）。停止後はほかの場所の成果を取り込めません。設定の publisher で担当を変えられます。`
  ));
  alertText.hidden = true;
  openDialog(dialog, button, closeButtons[0]);
  dialog.scrollTop = 0;
  target.closest(".ui-dialog-body").scrollTop = 0;
  if (dialog.scrollHeight <= dialog.clientHeight) closeButtons[1].focus();
});

form.addEventListener("submit", async event => {
  event.preventDefault();
  const asked = confirmed;
  const outcome = await send(asked.host, "drain", `${asked.label}を終了待ちにできませんでした`, `${asked.label}を終了待ちにできた`);
  if (outcome === null) return;
  if (outcome.error) {
    if (dialog.open && confirmed === asked) {
      alertText.hidden = false;
      alertText.replaceChildren(...textWithIdentifiers(outcome.error));
    } else setResult(outcome.error, "error");
  } else {
    if (confirmed === asked) closeDialog(dialog);
    setResult(`${asked.label}を終了待ちにしました。動いている仕事が終わると止まります。`, "success");
  }
  changed();
});
for (const element of closeButtons) element.addEventListener("click", () => closeDialog(dialog));
dialog.addEventListener("cancel", event => {
  event.preventDefault();
  if (!sending) closeDialog(dialog);
});

document.addEventListener("atk-loop-place", ({detail}) => {
  const next = detail?.switching ? null : detail;
  if (next && place && next.host !== place.host) setResult("");
  if (next || !detail?.switching) place = next;
  section.toggleAttribute("inert", Boolean(detail?.switching));
  show();
});
document.addEventListener("atk-loop-status", ({detail}) => {
  status = detail;
  show();
});
