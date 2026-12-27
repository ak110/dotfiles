import {BASE_PATH, PRESS_AGAIN, RESENDING, loadingState, setBusy, textWithIdentifiers} from "./common.js";
import {settleAnswer, writeRequest} from "./write_request.js";
import {decorateWiReferences} from "./wi_reference.js";
import {closeDialog, openDialog} from "./wi_feedback.js";

const section = document.getElementById("process-loop-drain");
const unusable = document.getElementById("process-loop-drain-unusable");
const placeText = document.getElementById("process-loop-drain-place");
const button = document.getElementById("process-loop-drain-button");
const result = document.getElementById("process-loop-drain-result");
const waiting = document.getElementById("process-loop-drain-waiting");
const reasons = document.getElementById("process-loop-drain-reasons");
const dialog = document.getElementById("process-loop-drain-dialog");
const form = document.getElementById("process-loop-drain-form");
const target = document.getElementById("process-loop-drain-target");
const publisher = document.getElementById("process-loop-drain-publisher");
const alertText = document.getElementById("process-loop-drain-alert");
const submit = document.getElementById("process-loop-drain-submit");
const closeButtons = ["process-loop-drain-close", "process-loop-drain-cancel"].map(id => document.getElementById(id));

let place = null;
let status = null;
let confirmed = null;
let sending = false;
let unknown = "";

let failed = false;
let reason = null;

function unusableReason() {
  const known = status !== null && (place === null || status.host === place.host);
  if (!known) return failed ? "process-loopの状況を取得できないため、停止できません。" : "";
  if (status.stopped === true) return "この場所のprocess-loopは動いていません。";
  if (status.stopped === false && place !== null) return null;
  return "この場所のprocess-loopが動いているかを確かめられないため、停止できません。";
}

export function failDrain() {
  failed = true;
  show();
}

function show() {
  const next = unusableReason();
  section.hidden = next !== null;
  unusable.hidden = next === null;
  if (next !== reason) unusable.replaceChildren(next || (next === null ? "" : loadingState("process-loopの状況を取得中")));
  reason = next;
  if (next !== null) return;
  placeText.replaceChildren(...textWithIdentifiers(place.label));
  placeText.className = place.name ? "visually-hidden" : "";
  button.textContent = status.drain ? "受け付けを再開" : "受け付けを止めて、終わったら停止";
  button.className = status.drain ? "button-secondary" : "button-danger";
  showReasons(status.drain?.waiting ?? []);
}

// 全部の行を作り直す案は、理由が減るたびにキーボードの位置を失うため採らない。 pyfltr: allow-comment(判断の理由)
function showReasons(texts) {
  waiting.hidden = !texts.length;
  for (const item of [...reasons.children]) if (!texts.includes(item.dataset.reason)) item.remove();
  texts.forEach((text, index) => {
    const next = reasons.children[index];
    if (next?.dataset.reason === text) return;
    const item = document.createElement("li");
    item.dataset.reason = text;
    item.append(...textWithIdentifiers(text));
    reasons.insertBefore(item, next ?? null);
    decorateWiReferences(item);
  });
  while (reasons.children.length > texts.length) reasons.lastElementChild.remove();
}

function setResult(message, tone) {
  result.hidden = !message;
  if (tone) result.dataset.tone = tone;
  result.setAttribute("role", tone === "error" ? "alert" : "status");
  result.replaceChildren(...textWithIdentifiers(message));
  if (message && document.activeElement === button) result.scrollIntoView({block: "nearest"});
}

function setSending(busy) {
  sending = busy;
  setBusy(button, busy);
  setBusy(submit, busy);
  for (const element of closeButtons) element.disabled = busy;
}

async function send(host, operation, action, showResending) {
  if (sending) return null;
  setSending(true);
  const {state, message} = await settleAnswer(writeRequest(`${BASE_PATH}/api/process-loop/drain`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({place: host, action: operation}),
    onResend: showResending,
  }), {action, check: PRESS_AGAIN});
  setSending(false);
  return {error: state === "done" ? "" : message, unknown: state === "unknown"};
}

function setAlert(message, tone = "error") {
  alertText.hidden = !message;
  alertText.dataset.tone = tone;
  alertText.setAttribute("role", tone === "error" ? "alert" : "status");
  alertText.replaceChildren(...textWithIdentifiers(message));
}

function closeConfirmation() {
  closeDialog(dialog);
  if (unknown) setResult(unknown, "error");
}

function changed() {
  document.dispatchEvent(new CustomEvent("atk-observation", {detail: {kind: "loop-status"}}));
}

button.addEventListener("click", async () => {
  if (sending) return;
  setResult("");
  if (status.drain) {
    const {label, host} = place;
    const outcome = await send(host, "resume", `${label}の受け付けを再開でき`, () => setResult(RESENDING, "warning"));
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
  setAlert("");
  unknown = "";
  openDialog(dialog, button, closeButtons[0]);
  dialog.scrollTop = 0;
  target.closest(".ui-dialog-body").scrollTop = 0;
  if (dialog.scrollHeight <= dialog.clientHeight) closeButtons[1].focus();
});

form.addEventListener("submit", async event => {
  event.preventDefault();
  const asked = confirmed;
  if (!sending) setAlert("");
  const outcome = await send(asked.host, "drain", `${asked.label}を終了待ちにでき`, () => setAlert(RESENDING, "warning"));
  if (outcome === null) return;
  setAlert("");
  unknown = outcome.unknown ? outcome.error : "";
  if (outcome.error) {
    if (dialog.open && confirmed === asked) {
      setAlert(outcome.error);
    } else setResult(outcome.error, "error");
  } else {
    if (confirmed === asked) closeDialog(dialog);
    setResult(`${asked.label}を終了待ちにしました。動いている仕事が終わると止まります。`, "success");
  }
  changed();
});
for (const element of closeButtons) element.addEventListener("click", closeConfirmation);
dialog.addEventListener("cancel", event => {
  event.preventDefault();
  if (!sending) closeConfirmation();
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
  failed = false;
  show();
});
show();
