// 書きかけの入力をブラウザーに残し、同じ欄を開き直した時に戻す。文字はlocalStorage、添付はIndexedDBに置く。 pyfltr: allow-comment
// 対象（WIのファイル名や設定のキー）ごとに保存先の名前を分け、送信・保存を終えたら消す。秘密の値は渡さない。 pyfltr: allow-comment
import {BASE_PATH, markDraftKept} from "./common.js";

const PREFIX = `atk:${BASE_PATH}:draft:`;
const RESTORED = "前回の書きかけを戻しました。";
// 送らないまま残った書きかけを消すまでの期間。 pyfltr: allow-comment
const KEEP_MS = 90 * 24 * 60 * 60_000;
// このタブが最後に読み書きした内容。ほかのタブが後から書いた書きかけを消さないために比べる。 pyfltr: allow-comment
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

// 残せた時だけtrueを返す。 pyfltr: allow-comment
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

// `raw`は消してよい内容。省くと、このタブが最後に読み書きした内容だけを消す。 pyfltr: allow-comment
export function forgetDraft(key, raw = known.get(key)) {
  try {
    if (!raw || localStorage.getItem(PREFIX + key) !== raw) return;
    localStorage.removeItem(PREFIX + key);
  } catch {
    return;
  }
  void writeDraftFiles(key, []).catch(() => {});
}

// 今の書きかけを送った後に、保存できたと分かったら消す処理を返す。送信中に書き足した内容は残る。 pyfltr: allow-comment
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

// `files`は`{name, file}`の配列。 pyfltr: allow-comment
export function writeDraftFiles(key, files) {
  return withFiles("readwrite", store => files.length ? store.put(files, key) : store.delete(key));
}

export async function readDraftFiles(key) {
  return await withFiles("readonly", store => store.get(key)).catch(() => undefined) ?? [];
}

// 期間を過ぎた書きかけと、文字の側が消えた添付を片付ける。 pyfltr: allow-comment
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

// 今の書きかけを控え、捨てた後に保存し直してから`resume`で欄へ戻す処理を返す。 pyfltr: allow-comment
export function draftUndo(key, resume) {
  const draft = readDraft(key);
  const files = readDraftFiles(key);
  return draft && (async () => {
    writeDraft(key, draft);
    await writeDraftFiles(key, await files).catch(() => {});
    resume();
  });
}

// 書きかけを戻したことと、元の値へ戻す操作を、`before`の前に出す。 pyfltr: allow-comment
// `discard`が処理を返した時は、次に書き始めるか案内を消すまで、捨てた書きかけを元に戻せる。 pyfltr: allow-comment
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
    // 捨てた後に別の書きかけを出していれば、その案内を残す。 pyfltr: allow-comment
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
    // 捨てた後に新しく書き始めたら、上書きしないよう元に戻す操作を消す。 pyfltr: allow-comment
    written() {
      if (undo) hide();
    },
  };
}

const valueOf = control => control.type === "checkbox" ? control.checked : control.value;
const initialOf = control => control.dataset.initialValue ?? (control.type === "checkbox" ? control.defaultChecked : control.defaultValue);

// 初期値から変えた欄だけを残す。変えた欄がなければ消す。 pyfltr: allow-comment
export function storeValues(key, controls, base) {
  const changed = [...controls.entries()].filter(([, control]) => valueOf(control) !== initialOf(control));
  if (!changed.length) {
    forgetDraft(key);
    return;
  }
  const kept = writeDraft(key, {values: Object.fromEntries(changed.map(([index, control]) => [index, valueOf(control)])), base});
  for (const [, control] of changed) markDraftKept(control, kept);
}

// 残した値を欄へ戻す。戻した欄があれば書きかけを返し、保存済みの値と同じなら消す。 pyfltr: allow-comment
export function restoreValues(key, controls) {
  const draft = readDraft(key);
  if (!draft) return null;
  for (const [index, value] of Object.entries(draft.values ?? {})) {
    const control = controls[index];
    if (!control) continue;
    if (control.type === "checkbox") control.checked = value;
    else control.value = value;
    // 選択肢がなくなった値は戻せない。 pyfltr: allow-comment
    if (valueOf(control) !== value) control.value = initialOf(control);
    else markDraftKept(control, true);
  }
  if (controls.some(control => valueOf(control) !== initialOf(control))) return draft;
  forgetDraft(key);
  return null;
}

// 固定の欄の組。入力のたびに残し、最初に1度だけ戻す。 pyfltr: allow-comment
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
