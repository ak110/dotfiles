import {BASE_PATH, setBusy, textWithIdentifiers} from "./common.js";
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
  button.textContent = status.drain ? "受け付けを再開" : "受け付けを止めて、終わったら停止";
}

function setResult(message, tone) {
  result.hidden = !message;
  if (tone) result.dataset.tone = tone;
  result.setAttribute("role", tone === "error" ? "alert" : "status");
  result.replaceChildren(...textWithIdentifiers(message));
}

async function send(host, action, pressed) {
  if (sending) return null;
  sending = true;
  setBusy(pressed, true);
  try {
    const response = await fetch(`${BASE_PATH}/api/process-loop/drain`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({place: host, action}),
    });
    const body = await response.json().catch(() => ({}));
    return response.ok ? {message: body.message} : {error: body.error ?? `HTTP ${response.status}`};
  } catch (error) {
    return {error: error.message};
  } finally {
    sending = false;
    setBusy(pressed, false);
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
    const outcome = await send(host, "resume", button);
    if (outcome === null) return;
    if (outcome.error) setResult(`${label}の受け付けを再開できませんでした: ${outcome.error}`, "error");
    else setResult(`${label}の受け付けを再開しました。`, "success");
    changed();
    return;
  }
  confirmed = place;
  target.replaceChildren(...textWithIdentifiers(place.label));
  const count = (status.publishes ?? []).length;
  publisher.hidden = !count;
  publisher.textContent = `この場所は${count}件のリポジトリの公開担当です。止まった後は、ほかの場所の成果が取り込まれません。担当は atk config repos set の --publisher で移します。`;
  alertText.hidden = true;
  openDialog(dialog, button, closeButtons[1]);
});

form.addEventListener("submit", async event => {
  event.preventDefault();
  const asked = confirmed;
  const outcome = await send(asked.host, "drain", submit);
  if (outcome === null) return;
  if (outcome.error) {
    const message = `${asked.label}を終了待ちにできませんでした: ${outcome.error}`;
    if (dialog.open && confirmed === asked) {
      alertText.hidden = false;
      alertText.replaceChildren(...textWithIdentifiers(message));
    } else setResult(message, "error");
  } else {
    if (confirmed === asked) closeDialog(dialog);
    setResult(`${asked.label}を終了待ちにしました。動いている仕事が終わると止まります。`, "success");
  }
  changed();
});
for (const element of closeButtons) element.addEventListener("click", () => closeDialog(dialog));
dialog.addEventListener("cancel", event => {
  event.preventDefault();
  closeDialog(dialog);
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
