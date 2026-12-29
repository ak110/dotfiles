import {BASE_PATH, PRESS_AGAIN, loadingState, renderList, setBusy, textWithIdentifiers} from "./common.js";
import {createOperation, nameResult, resultElement, showResult, writeResult} from "./operation.js";
import {askWrite, forgetWrite, settleAnswer, writeRequest} from "./write_request.js";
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
let shownHost = null;
let status = null;
let confirmed = null;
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
  renderList(reasons, texts, text => text, (text, shown) => {
    if (shown) return shown;
    const item = document.createElement("li");
    item.append(...textWithIdentifiers(text));
    decorateWiReferences(item);
    return item;
  });
}

const operation = createOperation(result, {
  name: () => "process-loop",
  changed(pressed) {
    for (const element of [button, submit]) setBusy(element, pressed !== null);
    for (const element of closeButtons) element.disabled = pressed !== null;
  },
});

// 送った後に場所を替えたら、今の場所の結果と取り違えないよう、操作のそばには出さない。 pyfltr: allow-comment(判断の理由)
const elsewhere = resultElement("");
nameResult(alertText, () => "process-loop");
nameResult(elsewhere, () => "process-loop");
const resultPlace = host => !section.inert && place?.host === host ? result : elsewhere;

async function send(pressed, host, request, action, texts) {
  waitingWrite = null;
  writeResult(elsewhere, "");
  const outcome = await operation.run(pressed, onResend => settleAnswer(writeRequest(`${BASE_PATH}/api/process-loop/drain`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({place: host, action: request}),
    onResend,
  }), {action, check: PRESS_AGAIN}), texts);
  unknown = outcome.state === "unknown" ? outcome.message : "";
  if (outcome.error?.write) waitingWrite = {write: outcome.error.write, action, texts};
  changed();
  // 送り直しの間に届いた更新は、もう届かない。 pyfltr: allow-comment(判断の理由)
  void settleWaitingWrite();
}

// 状態が変わるとボタンは逆の操作になり、押し直して結果を確かめられない。 pyfltr: allow-comment(判断の理由)
async function settleWaitingWrite() {
  const waiting = waitingWrite;
  if (!waiting || waiting.asking || operation.running) return;
  waiting.asking = true;
  const answer = await askWrite(waiting.write).catch(() => undefined);
  waiting.asking = false;
  if (answer === undefined || waitingWrite !== waiting || operation.running) return;
  if (answer) forgetWrite(waiting.write);
  waitingWrite = null;
  const check = "今の状態を確かめ、反映されていなければもう一度操作してください。";
  const outcome = await settleAnswer(answer ?? Promise.reject(new Error("控えがありません。")), {action: waiting.action, check});
  unknown = outcome.state === "unknown" ? outcome.message : "";
  writeResult(elsewhere, "");
  operation.finish(outcome, waiting.texts);
}

function closeConfirmation() {
  closeDialog(dialog);
  if (unknown) showResult(resultPlace(confirmed.host), unknown, "error");
}

function changed() {
  document.dispatchEvent(new CustomEvent("atk-observation", {detail: {kind: "loop-status"}}));
}

button.addEventListener("click", async () => {
  if (operation.running) return;
  if (status.drain) {
    const {label, host} = place;
    await send(button, host, "resume", `${label}の受け付けを再開でき`, {
      done: () => `${label}の受け付けを再開しました。`,
      place: () => resultPlace(host),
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
  writeResult(alertText, "");
  unknown = "";
  openDialog(dialog, button, closeButtons[0]);
  dialog.scrollTop = 0;
  target.closest(".ui-dialog-body").scrollTop = 0;
  if (dialog.scrollHeight <= dialog.clientHeight) closeButtons[1].focus();
});

form.addEventListener("submit", async event => {
  event.preventDefault();
  const asked = confirmed;
  if (operation.running) return;
  const shown = () => dialog.open && confirmed === asked;
  await send(submit, asked.host, "drain", `${asked.label}を終了待ちにでき`, {
    done() {
      writeResult(alertText, "");
      if (shown()) closeDialog(dialog);
      return `${asked.label}を終了待ちにしました。動いている仕事が終わると止まります。`;
    },
    place: () => shown() ? alertText : resultPlace(asked.host),
  });
});

for (const output of [alertText, result]) output.addEventListener("dismiss", () => { unknown = ""; });
for (const element of closeButtons) element.addEventListener("click", closeConfirmation);
dialog.addEventListener("cancel", event => {
  event.preventDefault();
  if (!operation.running) closeConfirmation();
});

document.addEventListener("atk-loop-place", ({detail}) => {
  const next = detail?.switching ? null : detail;
  if (next && next.host !== shownHost) {
    operation.clear();
    shownHost = next.host;
  }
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
