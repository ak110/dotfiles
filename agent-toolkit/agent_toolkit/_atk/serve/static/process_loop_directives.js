import {formatDisplayTime, keepEqualNodes, textWithIdentifiers, loadingState} from "./common.js";
import {holdFocus, itemsWith} from "./focus_keeper.js";
import {createCurrentRead} from "./current_read.js";
import {isReading, keptFor, keptLoading, readPlace, tabTops, view} from "./process_loop_places.js";
import {wiLink} from "./wi_reference.js";

const directivesButton = document.getElementById("process-loop-directives-button");
const directivesState = document.getElementById("process-loop-directives-state");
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

function directivesUnavailable(previous = lastDirectivesKey) {
  directivesState.hidden = false;
  directivesState.textContent = previous ? "最新の指示を取得できません。前回取得した内容です。" : "指示を取得できません。";
}

export function showDirectivesCount() {
  directivesButton.textContent = directivesCount && !view.switching ? `指示 (${directivesCount})` : "指示";
}

function directiveRow(meta, text) {
  const item = document.createElement("li");
  item.className = "process-loop-directive-item ui-stack";
  item.dataset.density = "compact";
  const header = document.createElement("div");
  header.className = "process-loop-directive-meta ui-actions";
  header.append(...meta);
  const body = document.createElement("p");
  body.className = "process-loop-directive-text";
  body.replaceChildren(...textWithIdentifiers(text));
  item.append(header, body);
  return item;
}

function secondaryText(text) {
  const element = document.createElement("span");
  element.className = "secondary-text";
  element.append(...textWithIdentifiers(text));
  return element;
}

function renderPolicy({wi, target, text, release}) {
  const item = directiveRow([wiLink(wi), secondaryText(`対象: ${target}`)], text);
  item.dataset.directiveId = wi;
  item.append(secondaryText(`解除: ${release}`));
  return item;
}

function renderLaneReason({at, text}) {
  return directiveRow(typeof at === "number" ? [secondaryText(formatDisplayTime(at * 1000))] : [], String(text ?? ""));
}

function renderDirectives(policies, laneReasonState, laneReason) {
  directivesBody.hidden = false;
  keptEmpty.hidden = policies.length > 0;
  const restoreFocus = holdFocus(keptList, {items: itemsWith("data-directive-id"), fallback: (_item, near) => [...near(), directivesButton]});
  keepEqualNodes(keptList, policies.map(renderPolicy));
  restoreFocus();
  const recorded = laneReasonState === "ok" && laneReason !== null && typeof laneReason === "object";
  laneReasonEmpty.hidden = recorded;
  laneReasonEmpty.textContent = laneReasonState === "none"
    ? "記録されている段取りはありません。"
    : "段取りを読み取れません。このホストのatkが古い場合は、更新すると表示されます。";
  keepEqualNodes(laneReasonList, recorded ? [renderLaneReason(laneReason)] : []);
  directivesCount = policies.length + (recorded ? 1 : 0);
  showDirectivesCount();
}

function applyDirectives(data) {
  if (data.stale) directivesUnavailable(true);
  else {
    directivesState.hidden = true;
    directivesState.textContent = "";
  }
  const key = JSON.stringify([data.policies, data.lane_reason_state, data.lane_reason]);
  if (key === lastDirectivesKey) return;
  lastDirectivesKey = key;
  renderDirectives(data.policies, data.lane_reason_state, data.lane_reason ?? null);
}

const directivesRead = createCurrentRead({
  kept: true, keptLoading: keptLoading("指示を取得中"),
  read: (host, {signal, opening, kept}) => readPlace("directives", host, {signal, fresh: !opening, kept}),
  notYetRead: isReading,
  show: applyDirectives,
  refuse: () => directivesUnavailable(),
});

export function refreshDirectives(host) {
  if (host === null) return;
  if (directivesRead.target === host) {
    void directivesRead.refresh();
    return;
  }
  lastDirectivesKey = null;
  tabTops.directives = 0;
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
