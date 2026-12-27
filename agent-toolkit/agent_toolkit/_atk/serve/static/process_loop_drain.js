import {BASE_PATH, PRESS_AGAIN, RESENDING, loadingState, setBusy, textWithIdentifiers} from "./common.js";
import {askWrite, settleAnswer, writeRequest} from "./write_request.js";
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
let waitingWrite = null;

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

async function send(host, operation, action, {showResending, finish}) {
  if (sending) return;
  waitingWrite = null;
  setSending(true);
  const {state, message, error} = await settleAnswer(writeRequest(`${BASE_PATH}/api/process-loop/drain`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({place: host, action: operation}),
    onResend: showResending,
  }), {action, check: PRESS_AGAIN});
  setSending(false);
  if (error?.write) waitingWrite = {write: error.write, action, finish};
  finish({error: state === "done" ? "" : message, unknown: state === "unknown"});
  changed();
  // 送り直しの間に届いた更新は、もう届かない。 pyfltr: allow-comment(判断の理由)
  void settleWaitingWrite();
}

// 状態が変わるとボタンは逆の操作になり、押し直して結果を確かめられない。 pyfltr: allow-comment(判断の理由)
async function settleWaitingWrite() {
  const waiting = waitingWrite;
  if (!waiting || waiting.asking || sending) return;
  waiting.asking = true;
  const answer = await askWrite(waiting.write).catch(() => undefined);
  waiting.asking = false;
  if (answer === undefined || waitingWrite !== waiting || sending) return;
  waitingWrite = null;
  const check = "今の状態を確かめ、反映されていなければもう一度操作してください。";
  const {state, message} = await settleAnswer(answer ?? Promise.reject(new Error("控えがありません。")), {action: waiting.action, check});
  waiting.finish({error: state === "done" ? "" : message, unknown: state === "unknown"});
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
    await send(host, "resume", `${label}の受け付けを再開でき`, {
      showResending: () => setResult(RESENDING, "warning"),
      finish: ({error}) => error ? setResult(error, "error") : setResult(`${label}の受け付けを再開しました。`, "success"),
    });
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
  if (sending) return;
  setAlert("");
  await send(asked.host, "drain", `${asked.label}を終了待ちにでき`, {
    showResending: () => setAlert(RESENDING, "warning"),
    finish: outcome => finishDrain(asked, outcome),
  });
});

function finishDrain(asked, {error, unknown: unsettled}) {
  const shown = dialog.open && confirmed === asked;
  setAlert(shown ? error : "");
  unknown = unsettled ? error : "";
  if (shown && error) return;
  if (shown) closeDialog(dialog);
  setResult(error || `${asked.label}を終了待ちにしました。動いている仕事が終わると止まります。`, error ? "error" : "success");
}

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
  void settleWaitingWrite();
});
show();
