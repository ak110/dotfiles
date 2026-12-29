import {SERVE_HOST} from "./common.js";
import {nameResult, resultElement, writeResult} from "./operation.js";
import {createDraftOffer, focusRestored, forgetDraft, hasRestorableValues, leaveField, restoreValues, storeValues} from "./drafts.js";

export function hostLabel(name) {
  return name || SERVE_HOST;
}

export function element(tag, text = "", className = "") {
  const result = document.createElement(tag);
  result.textContent = text;
  if (className) result.className = className;
  return result;
}

export function button(text, action, className = "") {
  const result = element("button", text, className);
  result.type = "button";
  result.addEventListener("click", action);
  return result;
}

export const SECTION_HEAD = ":scope > :is(.settings-section-heading, [data-host-failures])";

let fieldCount = 0;
export function nextFieldId() {
  return ++fieldCount;
}

export function control(choices, multiline, labels = {}) {
  const input = element(choices ? "select" : multiline ? "textarea" : "input");
  for (const choice of choices ?? []) input.append(new Option(labels[choice] ?? choice, choice));
  if (multiline) input.rows = 3;
  input.id = `settings-field-${nextFieldId()}`;
  return input;
}

export function readFailing(entry) {
  return Boolean(entry && (entry.state === "error" || entry.retrying));
}

export function setValue(input, value) {
  input.value = value;
  input.dataset.initialValue = input.value;
}

export function isProtectionSetting(key) {
  return key === "protected_env_names" || key === "protected_values";
}

export function arrayText(saved) {
  try {
    return JSON.parse(saved).join("\n");
  } catch {
    return saved;
  }
}

export function withSaved(data, payload, publicValue) {
  const {action, key} = payload;
  const value = publicValue ?? payload.value;
  if (action === "set") {
    const item = data.settings[key];
    const effective = item.effective === item.saved ? value : item.effective;
    return {...data, settings: {...data.settings, [key]: {...item, saved: value, effective}}};
  }
  if (action === "account-setting") {
    const usage = data.usage_display;
    const items = usage.account_settings[payload.engine].map(item => item.key !== key ? item :
      value === null ? {...item, value: data.settings[key]?.default, origin: "default"} : {...item, value, origin: "account"});
    return {...data, usage_display: {...usage, account_settings: {...usage.account_settings, [payload.engine]: items}}};
  }
  if (action === "repo" && payload.operation === "publisher") {
    return {...data, publishers: {...data.publishers, [payload.repo]: value}};
  }
  if (action === "repo" && payload.operation === "set") {
    const {action: _action, operation: _operation, repo, ...changes} = payload;
    for (const name of ["platforms", "branches"]) if (name in changes) changes[name] = changes[name].split(",").filter(Boolean);
    if ("merge_from" in changes) changes.merge_from = Object.fromEntries(changes.merge_from.split(",").filter(Boolean).map(pair => pair.split("=")));
    return {...data, repositories: {...data.repositories, [repo]: {...data.repositories?.[repo], ...changes}}};
  }
  if (["temporary", "temporary-value", "temporary-remove", "temporary-clear"].includes(action)) {
    const values = action === "temporary-clear" ? {} : {...data.temporary.values};
    if (action === "temporary-remove") delete values[key];
    else if (action !== "temporary-clear") values[key] = value;
    const until = action === "temporary" ? payload.until : data.temporary.until;
    const shared = Object.keys(values).some(name => name !== "claude_weekly_reserve");
    const reserve = action === "temporary-clear" || key === "claude_weekly_reserve" ? null : data.temporary.claude_weekly_reserve_until;
    return {...data, temporary: {...data.temporary, values, until: shared ? until : null, claude_weekly_reserve_until: reserve}};
  }
  return data;
}

export function joinList(text) {
  return text.split(/[,\n]/).map(part => part.trim()).filter(Boolean).join(",");
}

export function createRowSummary(title) {
  const summary = element("summary");
  const label = element("strong", title, "settings-row-label");
  const current = element("span", "", "settings-current-values");
  current.dataset.line = "";
  const unsaved = element("span", "", "settings-draft-state");
  unsaved.setAttribute("role", "img");
  unsaved.setAttribute("aria-label", "未保存");
  unsaved.title = "未保存";
  unsaved.hidden = true;
  summary.append(label, current, unsaved);
  return {summary, label, current, unsaved};
}

export function createSettingsHostRow(host, caption) {
  const wrapper = element("div", "", "ui-field");
  wrapper.dataset.host = host;
  const label = element("label", caption);
  label.title = caption;
  const value = element("div", "", "settings-host-value");
  wrapper.append(label, value);
  return {wrapper, label, value};
}

export function setHostCaption(label, names) {
  label.title = names.join("・");
  if (label.textContent === label.title && label.childElementCount === (names.length < 2 ? 0 : names.length)) return;
  if (names.length < 2) label.textContent = label.title;
  else label.replaceChildren(...names.flatMap((name, index) => [...(index ? ["・"] : []), element("span", name, "settings-host-name identifier")]));
}

export function createRow(item, host, rowElement) {
  const row = {
    item, host, inputs: [], pending: null, saved: undefined, offered: false, latest: "",
    element: rowElement, draftKey: `setting:${host}:${item.key}`, secret: false,
    result: resultElement("settings-row-result"),
    note: element("p", "", "settings-row-note secondary-text"),
  };
  nameResult(row.result, () => host ? `${item.name}（${host}）` : item.name);
  row.result.addEventListener("dismiss", () => { row.candidateError = null; });
  row.element.dataset.host = host;
  row.result.dataset.rowResult = "";
  row.note.hidden = true;
  return row;
}

const resultHomes = new WeakMap();

export function focusedField(container) {
  const field = document.activeElement?.closest(".settings-field");
  return container?.contains(field) ? field : null;
}

export function returnResult(result) {
  resultHomes.get(result)?.replaceWith(result);
  resultHomes.delete(result);
}

export function showResultIn(result, field) {
  returnResult(result);
  const home = document.createComment("");
  result.before(home);
  resultHomes.set(result, home);
  field.append(result);
  result.scrollIntoView({block: "nearest"});
}

export function rowDirty(row) {
  return Boolean(row.pending) || row.inputs.some(input => input.value !== input.dataset.initialValue);
}

// 入力を前回の書きかけへ移した後も、保存できなかった理由は、読んで保存し直すまで残す。 pyfltr: allow-comment(判断の理由)
export function keepsFailure(row) {
  return row.offered && row.result.getAttribute("role") === "alert";
}

export function rowOffersDraft(row) {
  return row.offered && row.inputs.length > 0;
}

export function storeRowDraft(row) {
  if (row.typedDraft) forgetDraft(row.typedDraft);
  row.typedDraft = "";
  if (row.secret || rowOffersDraft(row) && !rowDirty(row)) return;
  row.offered = false;
  storeValues(row.draftKey, row.inputs, row.saved);
}

export function offerRowDraft(row) {
  row.offered = !row.secret && hasRestorableValues(row.draftKey, row.inputs);
}

export function showSavedChange(row) {
  const latest = row.latest ? `（最新: ${row.latest}）` : "";
  writeResult(row.result, `保存値が変わりました${latest}。保存すると入力した値で上書きします。`);
}

function restoreRowDrafts(item) {
  const rows = item.collect().filter(rowOffersDraft);
  for (const row of rows) {
    row.offered = false;
    const draft = restoreValues(row.draftKey, row.inputs);
    if (draft && draft.base !== row.saved) showSavedChange(row);
  }
  item.draftOffer.restored();
  item.block.dispatchEvent(new Event("change", {bubbles: true}));
  focusRestored(rows.flatMap(row => row.inputs));
}

const closing = new WeakMap();

export function onItemClose(block, close) {
  closing.set(block, close);
}

export function closeItem(block) {
  closing.get(block)?.();
}

export function closeRowDrafts(item) {
  for (const row of item.collect()) {
    if (row.pending || !rowDirty(row) || !leaveField(row.draftKey, row.inputs)) continue;
    row.candidateError = null;
    offerRowDraft(row);
    if (!keepsFailure(row)) writeResult(row.result, "");
  }
  if (!item.collect().some(rowOffersDraft)) item.draftOffer?.hide();
  item.block.dispatchEvent(new Event("change", {bubbles: true}));
}

export function syncDraftOffer(item) {
  const rows = item.collect();
  if (rows.some(rowOffersDraft)) {
    item.draftOffer ??= createDraftOffer(item.rows, () => restoreRowDrafts(item));
    if (!item.draftOffer.waiting) item.draftOffer.show();
  } else if (item.draftOffer?.waiting) item.draftOffer.replaced();
}

export function rowSavable(row) {
  if (!row.inputs.length) return false;
  if (!row.pending) return rowDirty(row);
  if (row.pending.payload.action === "set") return row.payload().value !== row.pending.payload.value;
  return row.inputs.some((input, index) => input.value !== row.pending.values[index]);
}

export function changesRepositoryField(row, index) {
  const input = row.inputs[index];
  return input.value !== input.dataset.initialValue ||
    Boolean(row.pending && input.value !== row.pending.values[index]);
}
