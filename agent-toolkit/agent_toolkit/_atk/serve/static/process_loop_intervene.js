import {BASE_PATH, formatDisplayTime, interruptedByShutdown, requireAnswer, setBusy, textWithIdentifiers, unansweredText} from "./common.js";
import {writeRequest} from "./write_request.js";
import {bindFormDraft} from "./drafts.js";

// process-loop画面から、`atk wi process-loop tell`と同じ伝言を送る。  // pyfltr: allow-comment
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
// pyfltr: allow-comment 結果の欄が示している伝言（ID、送信時に分かった届く範囲、確かめるボタン）。
// pyfltr: allow-comment 照会の応答はこれと一致する時だけ反映し、後から送った伝言の結果を古い応答で上書きしない。
let shown = null;
// pyfltr: allow-comment 画面が表示している場所（`host`は接続の値、`address`は伝言の宛先、`name`は場所の選択肢での名前）。
// pyfltr: allow-comment 一覧が無い時（1か所だけ）は`name`がnull、動いている場所が無ければ全体がnull。どちらも送り先を選ぶ余地が無いため、宛先を付けず示さない。
let place = null;
// pyfltr: allow-comment 場所の切り替えの応答を待つ間は、宛先が決まらないため1か所宛ての伝言を止める。
// pyfltr: allow-comment 続けて守る指示は全部の場所へ届き、選んだ場所に依らないため止めない。
let switching = false;

function showDestination() {
  scope.hidden = !place?.name;
  destination.hidden = !(switching || place?.name);
  destination.replaceChildren(...(destination.hidden ? [] : textWithIdentifiers(
    `伝言の送り先: ${keep.checked ? "動いている全部の場所と、後から動かし始めた場所" : switching ? "取得中…" : place.name}`
  )));
}

// pyfltr: allow-comment 送信中もボタンは無効にせず処理中の印を出し、フォーカスを保つ。
function setSending(value) {
  sending = value;
  setBusy(tellSubmit, value);
  syncSubmit();
}

function syncSubmit() {
  tellSubmit.disabled = !sending && switching && !keep.checked;
}

// pyfltr: allow-comment levelはsuccess・warning・errorのどれか。
// pyfltr: allow-comment 伝言のIDやホスト名を途中で折らないよう、文中の識別子を共通の部品で包む。
// pyfltr: allow-comment actionは結果の後ろに置くボタン。同じボタンが既に欄にあれば文だけを替え、ボタンのフォーカスを保つ。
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

// pyfltr: allow-comment `atk wi process-loop tell --status`と同じ区分で配達の状態を言い表す。
// pyfltr: allow-comment 配達の印は届ける役のスーパーバイザーが決まった印であり、オーケストレーターが受け取って処置したことは示さない。
// pyfltr: allow-comment 場所の一覧が無い時に送り、届いた場所も1つなら、場所を見分ける必要が無いためホスト名だけで示す。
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

// pyfltr: allow-comment 送信時に分かった届く範囲の注意。remoteが無いことは照会で変わらないため残し、
// pyfltr: allow-comment pushできていない注意は、配達の印が付いた（受付が他のホストへ届いた）時だけ外す。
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
  // pyfltr: allow-comment 同じ伝言の照会では既存のボタンを使い続け、押した後のフォーカスの位置を保つ。
  showResult(`伝言${entry.id}を送りました。状態: ${deliveryText(entry, status)}${notes.join("")}${release}`, level, entry.check);
}

function showCheckError(entry, message) {
  shown = entry;
  showResult(`伝言${entry.id}の配達を確認できませんでした: ${message}`, "error", entry.check);
}

// pyfltr: allow-comment 配達はオーケストレーターのturnの区切りで後から起きるため、結果の行から何度でも確かめ直せるようにする。
// pyfltr: allow-comment 照会中もボタンは無効にせず（フォーカスを失わせない）、二重の照会だけを止める。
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
  // pyfltr: allow-comment 照会の間に結果の欄が別の伝言か別の操作の結果へ替わっていれば、古い応答を捨てる。
  if (shown !== entry) return;
  if (failure === null) showDelivery(entry, status);
  else showCheckError(entry, failure);
}

// pyfltr: allow-comment 送信中も入力欄は操作できるため、送った値を控えて結果の表示に使い、
// pyfltr: allow-comment 応答を待つ間にユーザーが変えた入力は、送信後の片付けで消さない。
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
  // pyfltr: allow-comment 送信中に他へフォーカスを移していなければ、
  // pyfltr: allow-comment 送った伝言の「配達を確認」へ、送れなければ押したボタンへ戻す。
  if ([null, document.body, tellSubmit].includes(document.activeElement)) (next ?? tellSubmit).focus();
}

form.addEventListener("submit", send);
const draft = bindFormDraft({key: "intervene", controls: [request, keep], before: request, changed: showDestination});
keep.addEventListener("change", () => {
  syncSubmit();
  showDestination();
});
document.addEventListener("atk-loop-place", ({detail}) => {
  switching = Boolean(detail?.switching);
  if (!switching) place = detail;
  syncSubmit();
  showDestination();
});
