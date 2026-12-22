import {orderedRepositories, BASE_PATH, formatDisplayTime, interruptedByShutdown, repositoryShortName, textWithIdentifiers} from "./common.js";

// process-loop画面の「介入」。依頼文を入れて、スーパーバイザーの動くホストで`agent-toolkit:intervene`をrun-skillで起動するか、  // pyfltr: allow-comment
// 会話を起動せずに`atk wi process-loop tell`と同じ伝言としてそのまま送る。  // pyfltr: allow-comment
// 発話を読む妨げにならないよう既定で畳む。起動するホストと対象リポジトリは画面を表示した時に先に読み、  // pyfltr: allow-comment
// 開いた時は準備済みの候補を見せたまま読み直す。  // pyfltr: allow-comment
const details = document.getElementById("process-loop-intervene");
const form = document.getElementById("process-loop-intervene-form");
const repositoryLabel = document.getElementById("process-loop-intervene-repo-label");
const repository = document.getElementById("process-loop-intervene-repo");
const request = document.getElementById("process-loop-intervene-text");
const reason = document.getElementById("process-loop-intervene-reason");
const result = document.getElementById("process-loop-intervene-result");
const submit = document.getElementById("process-loop-intervene-submit");
const tellSubmit = document.getElementById("process-loop-tell-submit");
const keep = document.getElementById("process-loop-tell-keep");
const modes = document.getElementById("process-loop-intervene-modes");
const destination = document.getElementById("process-loop-tell-destination");
const API = `${BASE_PATH}/api/process-loop/intervene`;
const TELL_API = `${BASE_PATH}/api/process-loop/tell`;
const RELEASE_COMMAND = "atk wi process-loop tell --release";
let loading = 0;
let sending = false;
let launchable = false;
// pyfltr: allow-comment 対象リポジトリの候補を読んだ場所。起動は、候補と同じ場所に限る。
let launchHost = null;
// pyfltr: allow-comment 一度でも応答を得たか。得た後の読み直しは、候補を隠さず応答が届いた時に置き換える。
let prepared = false;
// pyfltr: allow-comment 結果の欄が示している伝言（ID、送信時に分かった届く範囲、確かめるボタン）。
// pyfltr: allow-comment 照会の応答はこれと一致する時だけ反映し、後から送った伝言や起動の結果を古い応答で上書きしない。
let shown = null;
// pyfltr: allow-comment 画面が表示している場所（`host`は接続の値、`address`は伝言の宛先、`name`は場所の選択肢での名前）。
// pyfltr: allow-comment 一覧が無い時（1か所だけ）は`name`がnull、動いている場所が無ければ全体がnull。どちらも送り先を選ぶ余地が無いため、宛先を付けず示さない。
let place = null;
// pyfltr: allow-comment 場所の切り替えの応答を待つ間は、宛先が決まらないため起動と1か所宛ての伝言を止める。
// pyfltr: allow-comment 続けて守る指示は全部の場所へ届き、選んだ場所に依らないため止めない。
let switching = false;

function showDestination() {
  destination.hidden = !details.open || !(switching || place?.name);
  destination.replaceChildren(...(destination.hidden ? [] : textWithIdentifiers(
    `伝言の送り先: ${keep.checked ? "動いている全部の場所と、後から動かし始めた場所" : switching ? "取得中…" : place.name}`
  )));
}

function hostLabel(host) {
  if (place?.name && place.host === (host ?? "")) return place.name;
  return host ? `ホスト${host}` : "serveのホスト";
}

// pyfltr: allow-comment 起動できない間は起動の欄（対象の選択、「起動」、2つの操作の使い分け）を出さず、理由の1行を示す（空の選択肢や押せないボタンを並べない）。
// pyfltr: allow-comment 伝言は共有の受付を経て届き、起動の対象やスーパーバイザーの稼働に依らないため、「伝言を送る」はその間も使える。
// pyfltr: allow-comment 画面の表示時の先読みは介入の欄を閉じたまま行うため、理由は控えておき、欄を開いている間だけ示す。
// pyfltr: allow-comment 閉じた欄に文を置くと、状況欄の本文に取得の失敗やホスト名が混ざる。
let pendingReason = null;
function showReason() {
  const message = details.open ? pendingReason : null;
  reason.textContent = message ?? "";
  reason.hidden = !message;
}

function setReason(message) {
  launchable = !message;
  pendingReason = message;
  showReason();
  repositoryLabel.hidden = !launchable;
  repository.hidden = !launchable;
  submit.hidden = !launchable;
  modes.hidden = !launchable;
  setSending(sending);
}

function setSending(value) {
  sending = value;
  submit.disabled = value || !launchable || switching;
  tellSubmit.disabled = value || (switching && !keep.checked);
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

async function loadTargets() {
  const current = ++loading;
  if (!prepared) setReason("起動するホストと対象リポジトリを確認しています…");
  if (switching) return;
  let data;
  try {
    const query = place ? `?${new URLSearchParams({place: place.host})}` : "";
    const response = await fetch(`${API}${query}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    data = await response.json();
  } catch (error) {
    if (current === loading) {
      prepared = true;
      setReason(`起動できるかを確認できません（${error.message}）。「介入」を開き直すと再確認します。`);
    }
    return;
  }
  if (current !== loading) return;
  prepared = true;
  launchHost = data.running ? data.host ?? "" : null;
  const selected = repository.value;
  repository.replaceChildren(...orderedRepositories(data.targets, item => item.repo).map(target => new Option(repositoryShortName(target.repo, target.short_name), target.path)));
  if (data.targets.some(target => target.path === selected)) repository.value = selected;
  if (!data.running) {
    setReason("スーパーバイザーが動いていないため起動できません。伝言は次に起動したスーパーバイザーが届けます。");
    return;
  }
  if (data.error) setReason(`${data.error}。`);
  else if (!data.targets.length) {
    setReason(`${hostLabel(data.host)}に、process-loopが有効で作業ツリーのパスを持つ登録がありません。そのホストで atk config repos set <リポジトリ> --process-loop --path <作業ツリー> を実行します。`);
  } else setReason(null);
}

function failureText(prefix, response, body) {
  return interruptedByShutdown(body) ? body.error : `${prefix}: ${body.error ?? `HTTP ${response.status}`}`;
}

// pyfltr: allow-comment 送信中も入力欄は操作できるため、送った値を控えて結果の表示に使い、
// pyfltr: allow-comment 応答を待つ間にユーザーが変えた入力は、送信後の片付けで消さない。
async function launch() {
  let message;
  let level = "error";
  const text = request.value;
  try {
    const response = await fetch(API, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({path: repository.value, text, ...(launchHost === null ? {} : {place: launchHost})}),
    });
    const body = await response.json().catch(() => ({}));
    if (response.status === 202) {
      message = "起動を受け付けました。";
      level = "success";
      if (request.value === text) request.value = "";
    } else {
      message = failureText("起動できませんでした", response, body);
    }
  } catch (error) {
    message = `起動できませんでした: ${error.message}`;
  }
  shown = null;
  showResult(message, level);
  return null;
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
  check.className = "button-text";
  check.textContent = "配達を確認";
  check.addEventListener("click", () => void checkDelivery(entry));
  return check;
}

async function checkDelivery(entry) {
  if (entry.checking) return;
  entry.checking = true;
  entry.check.setAttribute("aria-busy", "true");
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
    entry.check.removeAttribute("aria-busy");
  }
  // pyfltr: allow-comment 照会の間に結果の欄が別の伝言か別の操作の結果へ替わっていれば、古い応答を捨てる。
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
    const response = await fetch(TELL_API, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({text, keep: keepValue, ...(target ? {to: target.address} : {})}),
    });
    const body = await response.json().catch(() => ({}));
    if (response.status === 202) {
      const entry = {id: body.id, hasRemote: body.has_remote, pushed: body.pushed, keep: keepValue, listed, destination: target?.name, checking: false};
      entry.check = checkButton(entry);
      if (request.value === text) request.value = "";
      if (keep.checked === keepValue) keep.checked = false;
      showDestination();
      showDelivery(entry, body);
      return entry.check;
    }
    message = failureText("伝言を送れませんでした", response, body);
  } catch (error) {
    message = `伝言を送れませんでした: ${error.message}`;
  }
  shown = null;
  showResult(message, "error");
  return null;
}

// pyfltr: allow-comment 「起動」と「伝言を送る」は同じ依頼文を使い、押したボタンで送り先を分ける。
async function send(event) {
  event.preventDefault();
  const telling = event.submitter === tellSubmit || !launchable;
  if (sending || (telling ? tellSubmit.disabled : submit.disabled)) return;
  if (!request.value.trim()) {
    shown = null;
    showResult("依頼文を入力してください。", "error");
    request.focus();
    return;
  }
  const pressed = telling ? tellSubmit : submit;
  setSending(true);
  let next = null;
  try {
    next = await (telling ? tell() : launch());
  } finally {
    setSending(false);
  }
  // pyfltr: allow-comment 押したボタンは送信中に無効になりフォーカスを失う。他へフォーカスを移していなければ、
  // pyfltr: allow-comment 送った伝言の「配達を確認」へ、それ以外は押したボタンへ戻す。
  if (document.activeElement === null || document.activeElement === document.body || document.activeElement === pressed) {
    (next ?? (pressed.hidden ? tellSubmit : pressed)).focus();
  }
}

details.addEventListener("toggle", () => {
  showReason();
  showDestination();
  if (details.open) void loadTargets();
});
document.addEventListener("atk-screen-change", event => {
  if (event.detail === "process-loop") void loadTargets();
});
// pyfltr: allow-comment 欄の中のラベル・説明文・余白を押すと、フォーカスは欄の外の状況欄（tabindex="0"）へ移る。
// pyfltr: allow-comment 押した場所で内外を決め、欄の中を押している間のフォーカスの移動では閉じない。
let pressedInside = false;
document.addEventListener("pointerdown", event => { pressedInside = details.contains(event.target); }, true);
for (const type of ["pointerup", "pointercancel", "click"]) {
  document.addEventListener(type, () => { pressedInside = false; }, true);
}
// pyfltr: allow-comment 欄の操作が開く確認へフォーカスが移った時も、閉じた後に欄へ戻れるよう閉じない。
document.addEventListener("focusin", event => {
  if (details.open && !pressedInside && !details.contains(event.target) && !event.target.closest("dialog")) details.open = false;
});
form.addEventListener("submit", send);
keep.addEventListener("change", () => {
  setSending(sending);
  showDestination();
});
document.addEventListener("atk-loop-place", ({detail}) => {
  switching = Boolean(detail?.switching);
  if (!switching) place = detail;
  setSending(sending);
  showDestination();
  if (!switching && prepared && launchHost === (place?.host ?? null)) return;
  // pyfltr: allow-comment 前の場所の候補で起動させないよう、読み直すまで起動の欄を閉じる。
  prepared = false;
  void loadTargets();
});
