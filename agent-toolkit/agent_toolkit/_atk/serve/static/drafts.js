import {BASE_PATH, markDraftKept} from "./common.js";

const PREFIX = `atk:${BASE_PATH}:draft:`;
const RESTORED = "前回の書きかけを戻しました。";
const KEEP_MS = 90 * 24 * 60 * 60_000;
const known = new Map();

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
  try {
    if (!raw || localStorage.getItem(PREFIX + key) !== raw) return;
    localStorage.removeItem(PREFIX + key);
  } catch {
    return;
  }
  void writeDraftFiles(key, []).catch(() => {});
}

export function draftSent(key) {
  const raw = known.get(key);
  return () => forgetDraft(key, raw);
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

export function draftUndo(key, resume) {
  const draft = readDraft(key);
  const files = readDraftFiles(key);
  return draft && (async () => {
    writeDraft(key, draft);
    await writeDraftFiles(key, await files).catch(() => {});
    resume();
  });
}

export function createDraftNotice(before, discard) {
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
  let undo = null;
  const hide = () => {
    undo = null;
    element.hidden = true;
  };
  button.addEventListener("click", async () => {
    const back = undo;
    hide();
    if (back) {
      back();
      return;
    }
    const restore = await discard();
    if (!restore || !element.hidden) return;
    undo = restore;
    text.textContent = "書きかけを捨てました。";
    button.textContent = "元に戻す";
    element.hidden = false;
  });
  element.append(text, button);
  before.before(element);
  return {
    show(detail = "") {
      undo = null;
      element.hidden = false;
      text.textContent = RESTORED + detail;
      button.textContent = "書きかけを捨てる";
    },
    hide,
    written() {
      if (undo) hide();
    },
  };
}

const valueOf = control => control.type === "checkbox" ? control.checked : control.value;
const initialOf = control => control.dataset.initialValue ?? (control.type === "checkbox" ? control.defaultChecked : control.defaultValue);

export function storeValues(key, controls, base) {
  const changed = [...controls.entries()].filter(([, control]) => valueOf(control) !== initialOf(control));
  if (!changed.length) {
    forgetDraft(key);
    return;
  }
  const kept = writeDraft(key, {values: Object.fromEntries(changed.map(([index, control]) => [index, valueOf(control)])), base});
  for (const [, control] of changed) markDraftKept(control, kept);
}

export function restoreValues(key, controls) {
  const draft = readDraft(key);
  if (!draft) return null;
  for (const [index, value] of Object.entries(draft.values ?? {})) {
    const control = controls[index];
    if (!control) continue;
    if (control.type === "checkbox") control.checked = value;
    else control.value = value;
    if (valueOf(control) !== value) control.value = initialOf(control);
    else markDraftKept(control, true);
  }
  if (controls.some(control => valueOf(control) !== initialOf(control))) return draft;
  forgetDraft(key);
  return null;
}

export function bindFormDraft({key, controls, before, changed = () => {}}) {
  const store = () => {
    storeValues(key, controls);
    if (controls.every(control => valueOf(control) === initialOf(control))) notice.hide();
    else notice.written();
  };
  const restore = () => {
    if (restoreValues(key, controls)) notice.show();
    changed();
  };
  const notice = createDraftNotice(before, () => {
    const undo = draftUndo(key, () => {
      restore();
      controls[0].focus();
    });
    for (const control of controls) {
      if (control.type === "checkbox") control.checked = control.defaultChecked;
      else control.value = initialOf(control);
    }
    store();
    changed();
    controls[0].focus();
    return undo;
  });
  for (const control of controls) control.addEventListener("input", store);
  restore();
  return {store};
}
