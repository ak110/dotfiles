import {SERVE_HOST} from "./common.js";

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

// 既に正しい位置にある要素を付け直すと、入力中のフォーカスが外れる。  pyfltr: allow-comment
export function place(parent, node, index) {
  if (parent.children[index] !== node) parent.insertBefore(node, parent.children[index] ?? null);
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

export function joinList(text) {
  return text.split(",").map(part => part.trim()).filter(Boolean).join(",");
}

// pyfltr: allow-comment 値の右端をそろえるため、未保存にならない行にも未保存の印の幅を置く。
export function createRowSummary(title) {
  const summary = element("summary");
  const label = element("strong", title, "settings-row-label");
  const current = element("span", "", "settings-current-values ui-disclosure-row-line");
  const unsaved = element("span", "", "settings-draft-state");
  unsaved.setAttribute("role", "img");
  unsaved.setAttribute("aria-label", "未保存");
  unsaved.title = "未保存";
  unsaved.hidden = true;
  summary.append(label, current, unsaved);
  return {summary, label, current, unsaved};
}

export function createSettingsHostRow(host, caption) {
  const wrapper = element("div", "", "settings-host-row");
  wrapper.dataset.host = host;
  const label = element("label", caption);
  label.title = caption;
  const value = element("div", "", "settings-host-value ui-cluster");
  wrapper.append(label, value);
  return {wrapper, label, value};
}

// pyfltr: allow-comment 複数の端末をまとめた見出しは端末名の間で折り返し、全ての名前を読めるようにする。1つの端末名は途中で折らず、列に収まらなければ省略する。
export function setHostCaption(label, names) {
  label.title = names.join("・");
  if (names.length < 2) label.textContent = label.title;
  else label.replaceChildren(...names.flatMap((name, index) => [...(index ? ["・"] : []), element("span", name, "settings-host-name")]));
}

export function createRow(item, host, rowElement) {
  const row = {
    item, host, inputs: [], pending: null, saved: undefined,
    element: rowElement,
    result: element("p", "", "settings-row-result"),
    note: element("p", "", "settings-row-note secondary-text"),
  };
  row.element.dataset.host = host;
  row.result.dataset.rowResult = "";
  row.result.setAttribute("role", "status");
  row.note.hidden = true;
  return row;
}

export function rowDirty(row) {
  return Boolean(row.pending) || row.inputs.some(input => input.value !== input.dataset.initialValue);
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
