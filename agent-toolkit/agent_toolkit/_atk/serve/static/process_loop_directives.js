import {BASE_PATH, formatDisplayTime, keepEqualNodes, setBusy, textWithIdentifiers, loadingState} from "./common.js";
import {confirmAction} from "./confirm_dialog.js";
import {holdFocus, itemsWith} from "./focus_keeper.js";
import {settleAnswer, writeRequest} from "./write_request.js";
import {createCurrentRead} from "./current_read.js";
import {keptFor, keptLoading, readPlace, tabTops, view} from "./process_loop_places.js";

const directivesButton = document.getElementById("process-loop-directives-button");
const directivesState = document.getElementById("process-loop-directives-state");
const directivesResult = document.getElementById("process-loop-directives-result");
const directivesBody = document.getElementById("process-loop-directives-body");
const keptEmpty = document.getElementById("process-loop-kept-empty");
const keptList = document.getElementById("process-loop-kept-list");
const laneReasonEmpty = document.getElementById("process-loop-lane-reason-empty");
const laneReasonList = document.getElementById("process-loop-lane-reason-list");
let lastDirectivesKey = null;
let directivesCount = 0;

export function failDirectives() {
  if (directivesRead.target !== undefined) directivesRead.adopt(directivesRead.target);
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
  if (text && directivesBody.contains(document.activeElement)) directivesResult.scrollIntoView({block: "nearest"});
}

async function releaseKeptDirective(id, button) {
  setBusy(button, true);
  setDirectivesResult("", "");
  const {state, payload, message} = await settleAnswer(
    writeRequest(`${BASE_PATH}/api/process-loop/tell/${encodeURIComponent(id)}/release`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
    }),
    {action: `指示 ${id} の解除を送れ`, check: "一覧を見て、指示が残り続けるならもう一度押してください。"},
  );
  setBusy(button, false);
  if (state !== "done") {
    button.focus();
    setDirectivesResult(message, "error");
    return;
  }
  setDirectivesResult(`指示 ${id} の解除を送信しました（伝言ID: ${payload.id}）。スーパーバイザーへ届くと一覧から外れます。`, "success");
  button.setAttribute("aria-disabled", "true");
  directivesResult.focus();
  void refreshDirectives(view.wanted);
}

function renderDirectiveRow(row, {releasable, waiting = false}) {
  const item = document.createElement("li");
  item.className = "process-loop-directive-item ui-stack";
  item.dataset.density = "compact";
  item.dataset.directiveId = row.id ?? "";
  const header = document.createElement("div");
  header.className = "process-loop-directive-meta ui-actions";
  if (typeof row.at === "number") {
    const time = document.createElement("span");
    time.className = "secondary-text";
    time.textContent = formatDisplayTime(row.at * 1000);
    header.append(time);
  }
  if (releasable && row.id) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button-danger process-loop-directive-release";
    button.dataset.end = "";
    button.textContent = "解除";
    button.disabled = waiting;
    button.setAttribute("aria-label", `解除: ${row.id}`);
    button.addEventListener("click", async () => {
      if (button.getAttribute("aria-disabled") === "true") return;
      if (await confirmAction({title: "指示の解除の確認", text: `次の指示を解除しますか？守られなくなり、一覧からも消えます。\n\n${row.text ?? ""}`,
        action: "解除する", danger: true})) void releaseKeptDirective(row.id, button);
    });
    header.append(button);
  }
  const body = document.createElement("p");
  body.className = "process-loop-directive-text";
  body.replaceChildren(...textWithIdentifiers(String(row.text ?? "")));
  item.append(header, body);
  return item;
}

function renderDirectives(kept, laneReasonState, laneReason, waiting) {
  directivesBody.hidden = false;
  keptEmpty.hidden = kept.length > 0;
  const restoreFocus = holdFocus(keptList, {items: itemsWith("data-directive-id"), fallback: (_item, near) => [...near(), directivesButton]});
  keepEqualNodes(keptList, kept.map(row => renderDirectiveRow(row, {releasable: true, waiting})));
  restoreFocus();
  const recorded = laneReasonState === "ok" && laneReason !== null && typeof laneReason === "object";
  laneReasonEmpty.hidden = recorded;
  laneReasonEmpty.textContent = laneReasonState === "none"
    ? "記録されている段取りはありません。"
    : "段取りを読み取れません。このホストのatkが古い場合は、更新すると表示されます。";
  keepEqualNodes(laneReasonList, recorded ? [renderDirectiveRow(laneReason, {releasable: false})] : []);
  directivesCount = kept.length + (recorded ? 1 : 0);
  showDirectivesCount();
}

function applyDirectives(data, {kept: earlier = false} = {}) {
  directivesState.hidden = true;
  directivesState.textContent = "";
  const key = JSON.stringify({kept: data.kept, laneReasonState: data.lane_reason_state, laneReason: data.lane_reason, earlier});
  if (key === lastDirectivesKey) return;
  lastDirectivesKey = key;
  renderDirectives(data.kept, data.lane_reason_state, data.lane_reason ?? null, earlier);
}

const directivesRead = createCurrentRead({
  kept: true, keptLoading: keptLoading("指示を取得中"),
  read: (host, {signal, opening, kept}) => readPlace("directives", host, {signal, fresh: !opening, kept}),
  show: applyDirectives,
  refuse: directivesUnavailable,
});

export function refreshDirectives(host) {
  if (host === null) return;
  if (directivesRead.target === host) {
    void directivesRead.refresh();
    return;
  }
  lastDirectivesKey = null;
  tabTops.directives = 0;
  setDirectivesResult("", "");
  const data = keptFor("directives", host);
  if (data) applyDirectives(data);
  else {
    directivesBody.hidden = true;
    directivesState.hidden = false;
    directivesState.replaceChildren(loadingState("指示を取得中"));
    directivesCount = 0;
    showDirectivesCount();
  }
  void directivesRead.open(host);
}
