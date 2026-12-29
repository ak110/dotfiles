import {BASE_PATH, markDraftKept, markRestored} from "./common.js";

const PREFIX = `atk:${BASE_PATH}:draft:`;
const KEEP_MS = 90 * 24 * 60 * 60_000;
const known = new Map();
const inField = new Set();

export function readDraft(key) {
  try {
    const raw = localStorage.getItem(PREFIX + key);
    known.set(key, raw);
    return raw === null ? null : JSON.parse(raw);
  } catch {
    return null;
  }
}

export function writeDraft(key, draft) {
  try {
    const raw = JSON.stringify({...draft, at: Date.now()});
    localStorage.setItem(PREFIX + key, raw);
    known.set(key, raw);
    return true;
  } catch {
    return false;
  }
}

export function forgetDraft(key, raw = known.get(key)) {
  inField.delete(key);
  try {
    if (!raw || localStorage.getItem(PREFIX + key) !== raw) return;
    localStorage.removeItem(PREFIX + key);
    known.delete(key);
  } catch {
    return;
  }
  void writeDraftFiles(key, []).catch(() => {});
}

export function draftSent(key) {
  let raw = known.get(key);
  return {
    forget: () => forgetDraft(key, raw),
    revise(changes, {create = false} = {}) {
      const draft = readDraft(key);
      if (!draft && !create || known.get(key) !== (raw ?? null) || !writeDraft(key, {...draft, ...changes})) return false;
      raw = known.get(key);
      return true;
    },
  };
}

export function draftKeys(prefix = "") {
  try {
    return Object.keys(localStorage).filter(name => name.startsWith(PREFIX + prefix)).map(name => name.slice(PREFIX.length));
  } catch {
    return [];
  }
}

let fileWork = Promise.resolve();

function withFiles(mode, run) {
  const work = fileWork.then(() => new Promise((resolve, reject) => {
    const opening = indexedDB.open(`atk:${BASE_PATH}:drafts`, 1);
    opening.onupgradeneeded = () => opening.result.createObjectStore("files");
    opening.onerror = () => reject(opening.error);
    opening.onsuccess = () => {
      const database = opening.result;
      const finish = settle => {
        database.close();
        settle();
      };
      try {
        const transaction = database.transaction("files", mode);
        const request = run(transaction.objectStore("files"));
        transaction.oncomplete = () => finish(() => resolve(request?.result));
        transaction.onabort = () => finish(() => reject(transaction.error));
      } catch (error) {
        finish(() => reject(error));
      }
    };
  }));
  fileWork = work.catch(() => {});
  return work;
}

export function writeDraftFiles(key, files) {
  return withFiles("readwrite", store => files.length ? store.put(files, key) : store.delete(key));
}

export async function readDraftFiles(key) {
  return await withFiles("readonly", store => store.get(key)).catch(() => undefined) ?? [];
}

function sweep() {
  for (const key of draftKeys()) {
    if (!(Date.now() - (readDraft(key)?.at ?? 0) < KEEP_MS)) forgetDraft(key);
    known.delete(key);
  }
  void withFiles("readwrite", store => {
    const names = store.getAllKeys();
    names.onsuccess = () => {
      const kept = new Set(draftKeys());
      for (const name of names.result) if (!kept.has(name)) store.delete(name);
    };
  }).catch(() => {});
}
sweep();

export function moveDraft(from, to) {
  let raw;
  try {
    raw = localStorage.getItem(PREFIX + from);
    if (raw === null || localStorage.getItem(PREFIX + to) !== null) return;
    localStorage.setItem(PREFIX + to, raw);
  } catch {
    return;
  }
  forgetDraft(from, raw);
}

export function createDraftOffer(before, restore) {
  const element = document.createElement("div");
  element.className = "ui-split";
  element.dataset.draftNotice = "";
  element.hidden = true;
  const text = document.createElement("span");
  text.className = "secondary-text";
  text.setAttribute("role", "status");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "button-secondary";
  button.textContent = "前回の書きかけを戻す";
  button.addEventListener("click", () => {
    if (waiting) restore();
  });
  let waiting = false;
  const settle = (offered, detail, shown) => {
    waiting = offered;
    text.textContent = detail;
    button.hidden = !offered;
    element.hidden = !shown;
    delete element.dataset.reserved;
  };
  element.append(text, button);
  // ラベルと欄の間に入れず、一組（ui-field）の上に置く。 pyfltr: allow-comment(判断の理由)
  (before.closest(".ui-field") ?? before).before(element);
  return {
    get waiting() { return waiting; },
    show(detail = "") { settle(true, detail, true); },
    restored(detail = "") { settle(false, detail, detail !== ""); },
    hide() { settle(false, "", false); },
    replaced() {
      waiting = false;
      element.dataset.reserved = "";
    },
  };
}

const valueOf = control => control.type === "checkbox" ? control.checked : control.value;
const initialOf = control => control.dataset.initialValue ?? (control.type === "checkbox" ? control.defaultChecked : control.defaultValue);
const isChanged = control => valueOf(control) !== initialOf(control);

function resetValues(controls) {
  for (const control of controls) {
    if (control.type === "checkbox") control.checked = control.defaultChecked;
    else control.value = initialOf(control);
  }
}

export function storeValues(key, controls, base) {
  const changed = [...controls.entries()].filter(([, control]) => isChanged(control));
  if (!changed.length) {
    forgetDraft(key);
    return;
  }
  inField.add(key);
  const kept = writeDraft(key, {values: Object.fromEntries(changed.map(([index, control]) => [index, valueOf(control)])), base});
  for (const [, control] of changed) markDraftKept(control, kept);
}

function accepts(control, value) {
  if (control.type === "checkbox") return typeof value === "boolean";
  const probe = control.cloneNode(true);
  probe.value = value;
  return probe.value === value;
}

function restorable(key, controls) {
  const draft = readDraft(key);
  const values = Object.entries(draft?.values ?? {}).map(([index, value]) => [controls[index], value])
    .filter(([control, value]) => control && value !== initialOf(control) && accepts(control, value));
  if (draft && !values.length) forgetDraft(key);
  return {draft, values};
}

export function restoreValues(key, controls) {
  const {draft, values} = restorable(key, controls);
  if (!values.length) return null;
  for (const [control, value] of values) {
    if (control.type === "checkbox") control.checked = value;
    else control.value = value;
    markRestored(control);
  }
  inField.add(key);
  return draft;
}

export const draftInField = key => inField.has(key);

export function hasRestorableValues(key, controls) {
  return restorable(key, controls).values.length > 0;
}

// 残せない入力（秘密の値と、保存に失敗した書きかけ）は、欄から消すと戻せないため、閉じても欄に保つ。
// pyfltr: allow-comment(判断の理由)
export function leaveField(key, controls) {
  if (controls.some(control => isChanged(control) && control.dataset.draftKept === undefined)) return false;
  inField.delete(key);
  resetValues(controls);
  return true;
}

export function focusRestored(controls) {
  controls.find(isChanged)?.focus();
}

export function bindFormDraft({key, controls, before, changed = () => {}, busy = () => false}) {
  for (const control of controls) {
    if (control.type !== "checkbox" && control.defaultValue !== undefined) control.dataset.initialValue ??= control.defaultValue;
  }
  const written = () => controls.some(control => control.matches("textarea, input:not([type=checkbox])") && isChanged(control));
  const offer = createDraftOffer(before, () => {
    resetValues(controls);
    restoreValues(key, controls);
    offer.restored();
    changed();
    focusRestored(controls);
  });
  const store = () => {
    if (offer.waiting) {
      if (!written()) return;
      offer.replaced();
    }
    storeValues(key, controls);
    if (!controls.some(isChanged)) offer.replaced();
  };
  for (const control of controls) control.addEventListener("input", store);
  const close = () => {
    if (busy() || !leaveField(key, controls)) return;
    if (hasRestorableValues(key, controls)) offer.show();
    else offer.hide();
    changed();
  };
  close();
  return {store, close};
}
