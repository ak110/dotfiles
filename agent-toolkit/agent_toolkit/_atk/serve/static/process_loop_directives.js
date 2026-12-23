import {BASE_PATH, formatDisplayTime, identifierElement, requireAnswer, setBusy, textWithIdentifiers, unansweredText} from "./common.js";
import {READING, keptFor, readPlace, tabTops, view} from "./process_loop_places.js";

// pyfltr: allow-comment process-loop画面の「指示」。続けて守る指示と、レーンの段取りを見せる。
const directivesButton = document.getElementById("process-loop-directives-button");
const directivesState = document.getElementById("process-loop-directives-state");
const directivesResult = document.getElementById("process-loop-directives-result");
const directivesBody = document.getElementById("process-loop-directives-body");
const keptEmpty = document.getElementById("process-loop-kept-empty");
const keptList = document.getElementById("process-loop-kept-list");
const laneReasonEmpty = document.getElementById("process-loop-lane-reason-empty");
const laneReasonList = document.getElementById("process-loop-lane-reason-list");
let directivesHost = null;
let directivesRequest = null;
let lastDirectivesKey = null;
let directivesCount = 0;

export function failDirectives() {
  directivesRequest?.abort();
  directivesUnavailable();
}

function directivesUnavailable() {
  directivesState.hidden = false;
  directivesState.textContent = lastDirectivesKey ? "最新の指示を取得できません。前回取得した内容です。" : "指示を取得できません。";
}

export function showDirectivesCount() {
  directivesButton.textContent = directivesCount && !view.switching ? `指示 (${directivesCount})` : "指示";
}

function setDirectivesResult(text, kind) {
  directivesResult.hidden = !text;
  if (kind) directivesResult.dataset.tone = kind;
  else delete directivesResult.dataset.tone;
  directivesResult.setAttribute("role", kind === "error" ? "alert" : "status");
  directivesResult.textContent = text;
}

async function releaseKeptDirective(id, button) {
  if (button.getAttribute("aria-disabled") === "true") return;
  setBusy(button, true);
  setDirectivesResult("", "");
  try {
    const response = requireAnswer(await fetch(`${BASE_PATH}/api/process-loop/tell/${encodeURIComponent(id)}/release`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
    }));
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      setDirectivesResult(data.error ?? `解除の伝言を送れません（HTTP ${response.status}）。`, "error");
      setBusy(button, false);
      button.focus();
      return;
    }
    setDirectivesResult(`指示 ${id} の解除を送信しました（伝言ID: ${data.id}）。スーパーバイザーへ届くと一覧から外れます。`, "success");
    // pyfltr: allow-comment 届いて一覧から外れるまで行は残るため、二重に送らせない。
    setBusy(button, false);
    button.setAttribute("aria-disabled", "true");
    directivesResult.focus();
    void refreshDirectives(view.wanted);
  } catch {
    setDirectivesResult(unansweredText("解除の伝言を送れた", "一覧を見て、指示が残り続けるならもう一度押してください。"), "error");
    setBusy(button, false);
    button.focus();
  }
}

function renderDirectiveRow(row, {releasable}) {
  const item = document.createElement("li");
  item.className = "process-loop-directive-item ui-stack";
  item.dataset.density = "compact";
  const header = document.createElement("div");
  header.className = "process-loop-directive-meta ui-actions";
  if (row.id) {
    const id = identifierElement(row.id);
    id.classList.add("secondary-text");
    header.append(id);
  }
  if (typeof row.at === "number") {
    const time = document.createElement("span");
    time.className = "secondary-text";
    time.textContent = formatDisplayTime(row.at * 1000);
    header.append(time);
  }
  if (releasable && row.id) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button-secondary process-loop-directive-release";
    button.dataset.end = "";
    button.textContent = "解除";
    button.setAttribute("aria-label", `解除: ${row.id}`);
    button.addEventListener("click", () => void releaseKeptDirective(row.id, button));
    header.append(button);
  }
  const body = document.createElement("p");
  body.className = "process-loop-directive-text";
  body.replaceChildren(...textWithIdentifiers(String(row.text ?? "")));
  item.append(header, body);
  return item;
}

function renderDirectives(kept, laneReasonState, laneReason) {
  directivesBody.hidden = false;
  keptEmpty.hidden = kept.length > 0;
  keptList.replaceChildren(...kept.map(row => renderDirectiveRow(row, {releasable: true})));
  const recorded = laneReasonState === "ok" && laneReason !== null && typeof laneReason === "object";
  laneReasonEmpty.hidden = recorded;
  laneReasonEmpty.textContent = laneReasonState === "none"
    ? "記録されている段取りはありません。"
    : "段取りを読み取れません。このホストのatkが古い場合は、更新すると表示されます。";
  laneReasonList.replaceChildren(...(recorded ? [renderDirectiveRow(laneReason, {releasable: false})] : []));
  directivesCount = kept.length + (recorded ? 1 : 0);
  showDirectivesCount();
}

function applyDirectives(data) {
  directivesState.hidden = true;
  directivesState.textContent = "";
  const key = JSON.stringify({kept: data.kept, laneReasonState: data.lane_reason_state, laneReason: data.lane_reason});
  if (key === lastDirectivesKey) return;
  lastDirectivesKey = key;
  renderDirectives(data.kept, data.lane_reason_state, data.lane_reason ?? null);
}

export async function refreshDirectives(host) {
  if (directivesHost !== host) {
    directivesRequest?.abort();
    directivesHost = host;
    lastDirectivesKey = null;
    tabTops.directives = 0;
    setDirectivesResult("", "");
    const data = keptFor("directives", host);
    if (data) applyDirectives(data);
    else {
      directivesBody.hidden = true;
      directivesState.hidden = false;
      directivesState.textContent = READING;
      directivesCount = 0;
      showDirectivesCount();
    }
  } else if (directivesRequest && !directivesRequest.signal.aborted) return;
  const request = new AbortController();
  directivesRequest = request;
  try {
    const data = await readPlace("directives", host, {signal: request.signal});
    if (request.signal.aborted) return;
    applyDirectives(data);
  } catch {
    if (!request.signal.aborted) directivesUnavailable();
  } finally {
    if (directivesRequest === request) directivesRequest = null;
  }
}
