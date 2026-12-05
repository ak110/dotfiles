import {BASE_PATH, readFailure, recordUpdateSuccess, setDisplayedReadError} from "./common.js";
import {registerScreen} from "./shell.js";
import {button, createSettingsView, rowDirty, rowSavable} from "./settings_view.js";

const content = document.getElementById("settings-content");
const navigation = document.getElementById("settings-nav");
const search = document.getElementById("settings-search");
const unsavedList = document.getElementById("settings-unsaved");
const LEGACY_REASON = "SSH先のatkが旧バージョンのため取得できません。SSH先のatkを更新してください。";

export class LegacySettingsError extends Error {}

// ホストごとの取得結果。stateはloading・ready・errorで、取得に失敗しても前回の値（data）は残す。  pyfltr: allow-comment
const entries = new Map([["", {state: "loading"}]]);
let names = [""];
// ホストごとに保存要求を直列にし、同じ項目へ続けた保存を送った順に反映する。  pyfltr: allow-comment
const queues = new Map();
const reads = new Map();

const view = createSettingsView({
  content, navigation,
  actions: {save: saveRows, run: runAction, retryHost: host => void loadHost(host, {retry: true}), changed: afterRender},
});

function render() {
  view.render({names, entries});
}

async function request(host, {payload, selection, wait = false, retry = false} = {}) {
  const parameters = new URLSearchParams();
  if (host) parameters.set("host", host);
  if (selection) parameters.set("selection", "1");
  if (wait) parameters.set("wait", "1");
  if (retry) parameters.set("retry", "1");
  const query = parameters.size ? "?" + parameters : "";
  const response = await fetch(BASE_PATH + "/api/settings" + query, payload ? {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
  } : {signal: AbortSignal.timeout(wait ? 115_000 : 45_000)});
  const data = await response.json();
  if (!response.ok) {
    const error = new Error([data.error, data.next_action].filter(Boolean).join(" "));
    error.status = response.status;
    throw error;
  }
  return data;
}

async function readRemote(host, retry) {
  let data = await request(host, {selection: true, retry});
  if (data.settings_state === "pending") data = await request(host, {selection: true, wait: true});
  if (data.settings_state === "legacy") throw new LegacySettingsError(LEGACY_REASON);
  if (data.settings_state !== "ready") throw new Error(data.automatic_errors?.[host] || "設定を取得できません。");
  return data;
}

export function readBudgetSettings(host, {retry = false} = {}) {
  return host ? readRemote(host, retry) : request("");
}

export function saveBudgetSetting(host, key, value, expected) {
  return enqueue(host, () => request(host, {payload: {action: "set", key, value, expected, confirm_saved: true}}));
}

function setHosts(hosts) {
  const next = ["", ...(hosts ?? [])];
  if (next.join("\n") === names.join("\n")) return false;
  names = next;
  for (const name of entries.keys()) if (!names.includes(name)) entries.delete(name);
  for (const name of names) if (!entries.has(name)) entries.set(name, {state: "loading"});
  return true;
}

// 同じホストの取得が進行中なら合流し、取得の結果だけを画面へ反映する。  pyfltr: allow-comment
function loadHost(host, {retry = false, background = false, fresh = false} = {}) {
  if (reads.has(host)) {
    const current = reads.get(host);
    return fresh ? current.then(() => loadHost(host, {fresh: true})) : current;
  }
  const entry = entries.get(host);
  if (!entry) return Promise.resolve();
  if (!background || entry.state === "error") {
    entries.set(host, {...entry, state: entry.data ? entry.state : "loading"});
  }
  const read = (async () => {
    try {
      const data = host ? await readRemote(host, retry) : await readLocal(background);
      if (!entries.has(host)) return;
      entries.set(host, {state: "ready", data});
      if (!host) {
        recordUpdateSuccess("settings", "refresh");
        if (setHosts(data.hosts)) for (const name of names) if (name) void loadHost(name);
      }
    } catch (error) {
      if (!entries.has(host)) return;
      const previous = entries.get(host);
      entries.set(host, {...previous, state: "error", reason: error.message || "設定を取得できません。"});
      if (!host) {
        setDisplayedReadError("settings", "refresh", error.message, () => loadHost("", {background: true}),
          () => loadHost("", {retry: true}));
      }
    } finally {
      reads.delete(host);
      render();
    }
  })();
  reads.set(host, read);
  render();
  return read;
}

async function readLocal(background) {
  try {
    return await request("");
  } catch (error) {
    if (background || readFailure(error.status) !== "temporary") throw error;
    await new Promise(resolve => setTimeout(resolve, 1500));
    return await request("");
  }
}

function enqueue(host, job) {
  const previous = queues.get(host) ?? Promise.resolve();
  const next = previous.then(job, job);
  queues.set(host, next);
  const clear = () => {
    if (queues.get(host) === next) queues.delete(host);
  };
  void next.then(clear, clear);
  return next;
}

function showSaving(row) {
  row.element.toggleAttribute("data-saving", Boolean(row.pending));
  if (!row.pending) return;
  const message = rowSavable(row) ? "前の値を保存中" : "保存中";
  if (row.result.firstElementChild?.classList.contains("inline-loading") && row.result.textContent === message) return;
  row.result.setAttribute("role", "status");
  const progress = document.createElement("span");
  progress.className = "inline-loading";
  progress.textContent = message;
  row.result.replaceChildren(progress);
  if (row.result.previousElementSibling === row.item.footer) revealResult(row);
}

function showResult(row, message, failed) {
  row.result.setAttribute("role", failed ? "alert" : "status");
  row.result.textContent = message;
  revealResult(row);
}

function revealResult(row) {
  const active = document.activeElement;
  if (active && row.item.block?.contains(active) && active.matches("button")) {
    row.result.scrollIntoView({block: "nearest"});
    if (row.result.previousElementSibling === row.item.footer) {
      const bounds = active.getBoundingClientRect();
      if (bounds.top < 0 || bounds.bottom > window.innerHeight) active.scrollIntoView({block: "center"});
    }
  }
}

// 直列送信した保存のうち、最後に受け付けた操作の結果だけを入力欄と表示へ反映する。  pyfltr: allow-comment
function saveRows(rows) {
  for (const row of rows) {
    if (!rowSavable(row)) continue;
    const payload = row.payload();
    const submitted = row.inputs.map(input => input.value);
    const save = {payload, values: submitted};
    row.pending = save;
    void enqueue(row.host, async () => {
      let message;
      let failed = false;
      try {
        await request(row.host, {payload: {...payload, ...(payload.action === "set" ? {expected: row.saved} : {})}});
        if (!row.host && payload.action === "repo") document.dispatchEvent(new Event("atk-repository-settings-change"));
      } catch (error) {
        failed = true;
        message = error.message;
      }
      await loadHost(row.host, {fresh: true});
      if (row.pending !== save) return;
      row.pending = null;
      const refreshed = entries.get(row.host);
      if (!failed && refreshed?.state !== "ready") {
        // 保存は成功したが読み直せなかった時は、入力した値を保存済みとして扱い、古い値へ戻さない。  pyfltr: allow-comment
        row.inputs.forEach((input, index) => {
          if (input.value === submitted[index]) input.dataset.initialValue = submitted[index];
        });
        message = `保存しました。最新の値を取得できませんでした: ${refreshed?.reason ?? ""}`;
      } else if (!failed) {
        row.inputs.forEach((input, index) => {
          if (input.value === submitted[index]) input.value = input.dataset.initialValue;
        });
        message = row.describe();
      }
      showSaving(row);
      showResult(row, message, failed);
      updateUnsaved();
    });
  }
  updateUnsaved();
}

async function runAction(host, payload, output, successMessage = "保存しました。") {
  output.setAttribute("role", "status");
  output.textContent = "保存中";
  return enqueue(host, async () => {
    try {
      await request(host, {payload});
      if (!host && payload.action === "repo") document.dispatchEvent(new Event("atk-repository-settings-change"));
      output.textContent = successMessage;
      return true;
    } catch (error) {
      output.setAttribute("role", "alert");
      output.textContent = error.message;
      return false;
    } finally {
      await loadHost(host, {fresh: true});
    }
  });
}

function filterSettings() {
  const needle = search.value.trim().toLowerCase();
  let count = 0;
  for (const block of content.querySelectorAll(".settings-row")) {
    const summary = block.querySelector(":scope > summary");
    const label = summary?.querySelector(".settings-row-label") ?? summary;
    const matches = Boolean(block.dataset.search?.includes(needle) || label?.textContent.toLowerCase().includes(needle));
    block.toggleAttribute("data-search-excluded", Boolean(needle) && !matches);
    if (!block.hidden && matches) count++;
  }
  view.showGroup(Boolean(needle));
  document.getElementById("settings-search-clear").hidden = !needle;
  document.getElementById("settings-no-matches").hidden = !needle || !entries.get("")?.data || count > 0;
}

function updateUnsaved() {
  const dirty = view.records().filter(record => {
    const rows = record.collect();
    const unsaved = rows.some(rowDirty);
    if (unsaved && !rows.some(rowSavable)) record.submit.setAttribute("aria-disabled", "true");
    else record.submit.removeAttribute("aria-disabled");
    for (const row of rows) showSaving(row);
    record.unsaved.hidden = !unsaved;
    return unsaved;
  });
  unsavedList.replaceChildren();
  if (!dirty.length) {
    window.removeEventListener("beforeunload", warnOnUnload);
    return;
  }
  window.addEventListener("beforeunload", warnOnUnload);
  const count = document.createElement("p");
  count.textContent = `未保存の変更: ${dirty.length}件`;
  unsavedList.append(count);
  for (const record of dirty) {
    unsavedList.append(button(`${record.block.querySelector(".settings-row-label").textContent}へ移動`, () => {
      const group = record.block.closest("section[id^=settings-group-]");
      if (group) view.setActiveGroup(group.id.replace("settings-group-", ""));
      search.value = "";
      filterSettings();
      record.block.open = true;
      const row = record.collect().find(rowSavable) ?? record.collect().find(rowDirty);
      (row?.inputs.find(input => input.value !== input.dataset.initialValue) ?? row?.inputs[0])?.focus();
    }));
  }
  unsavedList.append(button("未保存の変更を取り消す", () => {
    for (const record of dirty) {
      for (const row of record.collect()) {
        row.inputs.forEach((input, index) => {
          input.value = row.pending?.values[index] ?? input.dataset.initialValue;
        });
        if (row.result.getAttribute("role") === "alert") row.result.textContent = "";
      }
    }
    updateUnsaved();
  }));
}

function afterRender() {
  filterSettings();
  updateUnsaved();
}

function warnOnUnload(event) {
  event.preventDefault();
  event.returnValue = "";
}

search.addEventListener("input", filterSettings);
document.getElementById("settings-search-clear").addEventListener("click", () => {
  search.value = "";
  filterSettings();
  search.focus();
});
content.addEventListener("input", updateUnsaved);
content.addEventListener("change", updateUnsaved);
document.addEventListener("atk-screen-will-change", event => {
  if (document.body.dataset.screen === "settings" && unsavedList.hasChildNodes() &&
      !window.confirm("未保存の設定があります。この画面を離れますか？")) event.preventDefault();
});

function restoreSettingsFromUrl() {
  if (document.body.dataset.screen !== "settings") return;
  if (new URLSearchParams(location.search).get("group") === "usage") {
    view.setActiveGroup("usage");
    if (entries.get("")?.data) filterSettings();
  }
}

async function refreshSettings() {
  if (document.hidden) return;
  await Promise.all(names.map(name => loadHost(name, {background: true})));
  prepareRemotes();
}

let preparation;
function prepareRemotes() {
  if (preparation || names.length < 2) return;
  preparation = fetch(BASE_PATH + "/api/settings/prepare", {method: "POST"}).then(response => {
    if (!response.ok) preparation = undefined;
  }, () => { preparation = undefined; });
}

function init() {
  // pyfltr: allow-comment /settings の直ロードではサーバー側で先行取得を始めている。
  if (document.body.dataset.screen === "settings") preparation = Promise.resolve();
  restoreSettingsFromUrl();
  window.addEventListener("popstate", restoreSettingsFromUrl);
  setInterval(() => void refreshSettings(), 30_000);
  return loadHost("").then(prepareRemotes);
}

registerScreen("settings", {init});
