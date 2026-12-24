import {BASE_PATH, formatDisplayTime, interruptedByShutdown, requireAnswer, setBusy, textWithIdentifiers, unansweredText} from "./common.js";
import {writeRequest} from "./write_request.js";
import {bindFormDraft} from "./drafts.js";

const form = document.getElementById("process-loop-intervene-form");
const request = document.getElementById("process-loop-intervene-text");
const result = document.getElementById("process-loop-intervene-result");
const tellSubmit = document.getElementById("process-loop-tell-submit");
const keep = document.getElementById("process-loop-tell-keep");
const scope = document.getElementById("process-loop-tell-scope");
const destination = document.getElementById("process-loop-tell-destination");
const TELL_API = `${BASE_PATH}/api/process-loop/tell`;
const RELEASE_COMMAND = "atk wi process-loop tell --release";
let sending = false;
let shown = null;
let place = null;
let switching = false;

function showDestination() {
  scope.hidden = !place?.name;
  destination.hidden = !(switching || place?.name);
  destination.replaceChildren(...(destination.hidden ? [] : textWithIdentifiers(
    `伝言の送り先: ${keep.checked ? "動いている全部の場所と、後から動かし始めた場所" : switching ? "取得中…" : place.name}`
  )));
}

function setSending(value) {
  sending = value;
  setBusy(tellSubmit, value);
  syncSubmit();
}

function syncSubmit() {
  tellSubmit.disabled = !sending && switching && !keep.checked;
}

const resultText = document.createElement("span");
function showResult(message, level, action = null) {
  resultText.replaceChildren(...textWithIdentifiers(message));
  const kept = action !== null && action.parentNode === result && resultText.parentNode === result;
  if (!kept) result.replaceChildren(resultText, ...(action ? [" ", action] : []));
  if (["success", "warning", "error"].includes(level)) result.dataset.tone = level;
  else delete result.dataset.tone;
  result.hidden = false;
}

function failureText(prefix, response, body) {
  return interruptedByShutdown(body) ? body.error : `${prefix}: ${body.error ?? `HTTP ${response.status}`}`;
}

function deliveryText(entry, status) {
  const places = status.places ?? [];
  const brief = !entry.listed && places.length < 2;
  const who = places
    .map(({place: where, host, at}) => `${brief ? host ?? "ホスト不明" : where}のスーパーバイザー、${formatDisplayTime(at == null ? null : at * 1000)}`)
    .join("。");
  if (status.state === "delivered") {
    return `配達の印あり（${who}）。処置は発話で確かめます。`;
  }
  if (status.state === "withdrawn") return `取り下げ（${who}）。配達されません。`;
  return entry.destination ? `未配達（宛先: ${entry.destination}）。` : "未配達。";
}

function reachNotes(entry, status) {
  if (!entry.hasRemote) return ["private-notesにremoteが無いため、serveのホストのスーパーバイザーにしか届きません。"];
  if (!entry.pushed && status.state === "undelivered") {
    return ["private-notesへpushできていないため、他のホストのスーパーバイザーへはまだ届きません。"];
  }
  return [];
}

function showDelivery(entry, status) {
  const notes = reachNotes(entry, status);
  const release = entry.keep && status.state !== "withdrawn" ? `解除: ${RELEASE_COMMAND} ${entry.id}` : "";
  const level = notes.length ? "warning" : "success";
  shown = entry;
  showResult(`伝言${entry.id}を送りました。状態: ${deliveryText(entry, status)}${notes.join("")}${release}`, level, entry.check);
}

function showCheckError(entry, message) {
  shown = entry;
  showResult(`伝言${entry.id}の配達を確認できませんでした: ${message}`, "error", entry.check);
}

function checkButton(entry) {
  const check = document.createElement("button");
  check.type = "button";
  check.className = "button-secondary";
  check.textContent = "配達を確認";
  check.addEventListener("click", () => void checkDelivery(entry));
  return check;
}

async function checkDelivery(entry) {
  if (entry.checking) return;
  entry.checking = true;
  setBusy(entry.check, true);
  let status = null;
  let failure = null;
  try {
    const response = await fetch(`${TELL_API}/${encodeURIComponent(entry.id)}`, {cache: "no-store"});
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.error ?? `HTTP ${response.status}`);
    status = body;
  } catch (error) {
    failure = error.message;
  } finally {
    entry.checking = false;
    setBusy(entry.check, false);
  }
  if (shown !== entry) return;
  if (failure === null) showDelivery(entry, status);
  else showCheckError(entry, failure);
}

async function tell() {
  let message;
  const text = request.value;
  const keepValue = keep.checked;
  const target = !keepValue && place?.name ? place : null;
  const listed = Boolean(place?.name);
  try {
    const response = requireAnswer(await writeRequest(TELL_API, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({text, keep: keepValue, ...(target ? {to: target.address} : {})}),
    }));
    const body = await response.json().catch(() => ({}));
    if (response.status === 202) {
      const entry = {id: body.id, hasRemote: body.has_remote, pushed: body.pushed, keep: keepValue, listed, destination: target?.name, checking: false};
      entry.check = checkButton(entry);
      if (request.value === text) request.value = "";
      if (keep.checked === keepValue) keep.checked = false;
      draft.store();
      showDestination();
      showDelivery(entry, body);
      return entry.check;
    }
    message = failureText("伝言を送れませんでした", response, body);
  } catch {
    message = unansweredText("伝言を送れた", "依頼文は残っています。もう一度送ると、同じ伝言が2通届くことがあります。");
  }
  shown = null;
  showResult(message, "error");
  return null;
}

async function send(event) {
  event.preventDefault();
  if (sending || tellSubmit.disabled) return;
  if (!request.value.trim()) {
    shown = null;
    showResult("依頼文を入力してください。", "error");
    request.focus();
    return;
  }
  setSending(true);
  let next = null;
  try {
    next = await tell();
  } finally {
    setSending(false);
  }
  if ([null, document.body, tellSubmit].includes(document.activeElement)) (next ?? tellSubmit).focus();
}

form.addEventListener("submit", send);
const draft = bindFormDraft({key: "intervene", controls: [request, keep], before: request, changed: showDestination});
keep.addEventListener("change", () => {
  syncSubmit();
  showDestination();
});
document.addEventListener("atk-loop-status", ({detail}) => {
  document.getElementById("process-loop-tell-stopped").hidden = !detail.stopped;
});
document.addEventListener("atk-loop-place", ({detail}) => {
  switching = Boolean(detail?.switching);
  if (!switching) place = detail;
  syncSubmit();
  showDestination();
});
