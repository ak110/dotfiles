import {bindSearchScopeTooltip, INITIAL_HOSTS, orderedHosts, BASE_PATH, RESENDING, hurryReads, recordUpdateSuccess, recoverRead, requireAnswer, resyncWhenVisible, retryReadsNow, setDisplayedReadError} from "./common.js";
import {settleAnswer, writeRequest} from "./write_request.js";
import {registerScreen, writeSearch} from "./shell.js";
import {changesRepositoryField, focusedField, isProtectionSetting, readFailing, returnResult, rowDirty, rowSavable, showResultIn, storeRowDraft, syncDraftOffer, withSaved} from "./settings_parts.js";
import {createSettingsView} from "./settings_view.js";

const content = document.getElementById("settings-content");
const navigation = document.getElementById("settings-nav");
const search = document.getElementById("settings-search");
const PENDING_REASON = "設定を取得中です。少し待ってから再取得してください。";
const LEGACY_REASON = "SSH先のatkが旧バージョンのため取得できません。SSH先のatkを更新してください。";


const entries = new Map([["", {state: "loading"}]]);
let names = [""];
const queues = new Map();
const reads = new Map();
const follows = new Map();
let recoveries = 0;

const view = createSettingsView({
  content, navigation,
  actions: {save: saveRows, run: runAction, retryHost: host => void loadHost(host, {retry: true}), reload: () => loadHost("", {fresh: true}), changed: afterRender},
});

function render() {
  view.render({names, entries});
}

const runningActions = new WeakMap();

async function send(host, payload, operation = "保存", onResend = undefined) {
  const query = host ? "?" + new URLSearchParams({host}) : "";
  const {state, payload: data, reason, message} = await settleAnswer(writeRequest(BASE_PATH + "/api/settings" + query, {
    timeoutMs: 400_000, onResend,
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
  }), {action: `${operation}でき`, check: `${operation === "保存" ? "入力は残っています。" : ""}もう一度${operation}してください。`});
  if (state === "done") return data;
  if (state === "unknown") throw Object.assign(new Error(message), {outcomeUnknown: true});
  throw new Error(reason);
}

async function request(host, {selection, preload = false, wait = false, retry = false, prompt = false} = {}) {
  const parameters = new URLSearchParams();
  if (host) parameters.set("host", host);
  if (selection) parameters.set("selection", "1");
  if (wait) parameters.set("wait", "1");
  if (retry) parameters.set("retry", "1");
  const query = parameters.size ? "?" + parameters : "";
  const unanswered = () => {
    throw new Error("設定を取得できません。");
  };
  const url = BASE_PATH + "/api/settings" + query;
  const response = await recoverRead("settings", url, {
    prompt, headers: preload ? {"X-Atk-Preload": "1"} : {},
  }, wait ? 115_000 : 45_000).then(requireAnswer).catch(unanswered);
  const data = await response.json().catch(() => response.ok ? unanswered() : {error: `サーバーが処理できませんでした（HTTP ${response.status}）。`});
  if (!response.ok) {
    const error = new Error(data.next_action ? `${data.error.replace(/。$/, "")}。${data.next_action}` : data.error);
    error.status = response.status;
    throw error;
  }
  return data;
}

async function readRemote(host, retry, prompt) {
  if (retry) await writeRequest(BASE_PATH + "/api/settings/refresh?host=" + encodeURIComponent(host), {method: "POST"});
  const data = await request(host, {selection: true, retry, prompt});
  if (data.settings_state === "pending") return null;
  if (data.settings_state === "legacy") throw new Error(LEGACY_REASON);
  if (data.settings_state !== "ready") throw new Error(data.automatic_errors?.[host] || "設定を取得できません。");
  return data;
}

function setHosts(hosts) {
  const next = orderedHosts(hosts);
  if (next.join("\n") === names.join("\n")) return false;
  names = next;
  for (const name of entries.keys()) if (!names.includes(name)) entries.delete(name);
  for (const name of names) if (!entries.has(name)) entries.set(name, {state: "loading"});
  return true;
}

// 応答が止まっている間に求められた読み直しは、続いている読み取りの後の1回にまとめる。 pyfltr: allow-comment(判断の理由)
function followRead(host, {retry, background, prompt}) {
  const waiting = follows.get(host);
  if (waiting) {
    waiting.options.retry ||= retry;
    waiting.options.prompt ||= prompt;
    waiting.options.background &&= background;
    return waiting.read;
  }
  const options = {fresh: true, retry, background, prompt};
  const read = reads.get(host).then(() => {
    follows.delete(host);
    return loadHost(host, options);
  });
  follows.set(host, {options, read});
  return read;
}

function loadHost(host, {preload = false, retry = false, background = false, fresh = false, prompt = retry} = {}) {
  if (prompt) hurryReads("settings");
  // 自動の読み直しは長く続くため、その間も再取得を押せるように、押した時だけ処理中にする。 pyfltr: allow-comment(判断の理由)
  if (retry && entries.has(host)) entries.set(host, {...entries.get(host), pressed: true});
  if (reads.has(host)) {
    if (retry) render();
    if (!fresh && !retry) return reads.get(host);
    return followRead(host, {retry, background, prompt});
  }
  const entry = entries.get(host);
  if (!entry) return Promise.resolve();
  if (!background || entry.state === "error") {
    const retrying = entry.state === "error" || Boolean(entry.retrying);
    entries.set(host, {...entry, state: entry.data && !retry ? entry.state : "loading", retrying});
  }
  const began = recoveries;
  let again = false;
  const read = (async () => {
    try {
      const data = host ? await readRemote(host, retry, prompt) : await request("", {preload, prompt});
      if (!entries.has(host)) return;
      if (!data) {
        const current = entries.get(host);
        if (current.retrying) entries.set(host, {...current, state: "error", retrying: false, pressed: false, reason: PENDING_REASON});
        return;
      }
      const recovered = !host && readFailing(entries.get(host));
      entries.set(host, {state: "ready", data});
      if (!host) {
        if (recovered) readFailedHostsAgain();
        if (background && entry.data && JSON.stringify(entry.data.repositories) !== JSON.stringify(data.repositories)) {
          document.dispatchEvent(new Event("atk-repository-settings-change"));
        }
        recordUpdateSuccess("settings", "refresh");
        if (setHosts(data.hosts)) for (const name of names) if (name) void loadHost(name);
      }
      return true;
    } catch (error) {
      if (host) await loadHost("", {background: true, prompt});
      if (!entries.has(host)) return;
      again = Boolean(host) && began !== recoveries;
      if (again) return;
      const previous = entries.get(host);
      entries.set(host, {...previous, state: "error", retrying: false, pressed: false, reason: error.message || "設定を取得できません。"});
      if (!host) {
        setDisplayedReadError("settings", "refresh", error.message, () => loadHost("", {background: true}),
          {shown: Boolean(previous.data), manual: () => loadHost("", {retry: true})});
      }
    } finally {
      reads.delete(host);
      if (again) void loadHost(host, {background: true});
      render();
    }
  })();
  reads.set(host, read);
  render();
  return read;
}

function readFailedHostsAgain() {
  recoveries++;
  for (const name of names) {
    const entry = entries.get(name);
    if (!name || !readFailing(entry)) continue;
    entries.set(name, {...entry, state: "loading", retrying: false});
    void loadHost(name, {background: true});
  }
}

async function reloadSaved(hosts, payload, result) {
  if (result) retryReadsNow("settings");
  const loaded = await Promise.all(hosts.map(host => loadHost(host, {fresh: true, prompt: !result})));
  const stale = result ? hosts.filter((host, index) => !loaded[index] && entries.get(host)?.data) : [];
  if (!stale.length) return;
  for (const host of stale) {
    const entry = entries.get(host);
    entries.set(host, {...entry, data: withSaved(entry.data, payload, result.public_value)});
  }
  render();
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

function showSaving(record) {
  const rows = record.collect();
  for (const row of rows) row.element.toggleAttribute("data-saving", Boolean(row.pending));
  const pending = rows.filter(row => row.pending);
  if (!pending.length) return;
  const message = pending.some(rowSavable) ? "前の値を保存中" : "保存中";
  if (record.outcome.firstElementChild?.classList.contains("inline-loading") && record.outcome.textContent === message) return;
  record.outcome.setAttribute("role", "status");
  record.outcome.replaceChildren(progressText(message));
}

function progressText(message) {
  const progress = document.createElement("span");
  progress.className = "inline-loading";
  progress.textContent = message;
  return progress;
}

const missingCandidates = /に(?:claudeとcodex|claude|codex)の候補がありません/;

function showResult(row, message, failed, warning, single) {
  returnResult(row.result);
  row.candidateError = failed && row.stageControls && missingCandidates.test(message)
    ? message : null;
  if (failed) {
    row.result.setAttribute("role", "alert");
    row.result.textContent = message;
    if (isProtectionSetting(row.item.key) && document.activeElement === row.item.submit && row.inputs.length) {
      const [input] = row.inputs;
      input.focus({preventScroll: true});
      input.scrollIntoView({block: "center"});
      return;
    }
    const field = focusedField(row.element);
    if (field) {
      showResultIn(row.result, field);
      return;
    }
    revealResult(row.result, row.item);
    const [input] = row.inputs;
    const active = document.activeElement;
    if (single && row.inputs.length === 1 && rowDirty(row) && [row.item.submit, input, document.body].includes(active)) {
      input.focus({preventScroll: true});
      input.scrollIntoView({block: "nearest"});
    }
    return;
  }
  row.result.setAttribute("role", "status");
  row.result.textContent = warning ? message + warning : "";
  if (warning) {
    revealResult(row.result, row.item);
    const active = document.activeElement;
    if (row.item.block.contains(active) && active.matches("button")) active.scrollIntoView({block: "nearest"});
  }
  if (row.item.collect().some(other => other.pending)) return;
  row.item.outcome.setAttribute("role", "status");
  row.item.outcome.textContent = warning ? "" : message;
}

function revealResult(result, record) {
  const active = document.activeElement;
  if (active && record.block?.contains(active)) result.scrollIntoView({block: "nearest"});
}

function saveRows(rows) {
  for (const row of rows) {
    if (!rowSavable(row)) continue;
    const payload = row.payload();
    const submitted = row.inputs.map(input => input.value);
    const save = {payload, values: submitted, changed: row.inputs.map((_input, index) => changesRepositoryField(row, index))};
    row.pending = save;
    void enqueue(row.host, async () => {
      let message, warning, result;
      let failed = false;
      let unknown = false;
      try {
        const followPrevious = payload.action === "set" && payload.key !== "account_settings";
        result = await send(row.host, followPrevious ? {...payload, expected: row.expected} : payload, "保存", () => {
          if (row.pending === save) row.item.outcome.replaceChildren(progressText(RESENDING));
        });
        warning = result.warning;
        if (payload.operation === "publisher") result = {...result, public_value: submitted[0]};
        if (!row.host && payload.action === "repo") document.dispatchEvent(new Event("atk-repository-settings-change"));
      } catch (error) {
        failed = true;
        unknown = error.outcomeUnknown === true;
        const names = rows.length > 1 ? row.changedNames?.() : "";
        message = names ? `${names}${error.outcomeUnknown ? ": " : "を保存できません。"}${error.message}` : error.message;
      }
      await reloadSaved(row.peers ?? [row.host], payload, result);
      if (row.pending !== save) return;
      row.pending = null;
      // 読み直した保存済みの値が、送った値になっている。 pyfltr: allow-comment(判断の理由)
      if (unknown && !rowDirty(row)) {
        failed = false;
        message = undefined;
      }
      message ??= "保存しました。";
      if (!failed) {
        row.inputs.forEach((input, index) => {
          if (input.value === submitted[index]) input.value = input.dataset.initialValue;
        });
        storeRowDraft(row);
      }
      showSaving(row.item);
      showResult(row, message, failed, warning, rows.length === 1);
      updateUnsaved();
    });
  }
  updateUnsaved();
}

function showActions(output, {running, operation, failures}) {
  const failure = [...failures.values()].join(" ");
  output.setAttribute("role", failure ? "alert" : "status");
  output.classList.toggle("settings-long-result", Boolean(failure));
  output.replaceChildren(...[failure, running ? progressText(`${operation}中`) : ""].filter(Boolean).flatMap(part => [" ", part]).slice(1));
}

async function runAction(host, payload, output, operation = "保存") {
  const field = focusedField(output.closest(".settings-add-repository"));
  const pending = runningActions.get(output);
  const actions = pending?.unsettled ? pending : {running: 0, unsettled: 0, failures: new Map()};
  runningActions.set(output, actions);
  const forgetFailures = () => payload.action === "temporary-clear" ? actions.failures.clear() : actions.failures.delete(payload.key);
  forgetFailures();
  actions.running++;
  actions.unsettled++;
  actions.operation = operation;
  if (!actions.failures.size) returnResult(output);
  showActions(output, actions);
  return enqueue(host, async () => {
    let result;
    try {
      result = await send(host, payload, operation, () => { output.textContent = RESENDING; });
      if (!host && payload.action === "repo") document.dispatchEvent(new Event("atk-repository-settings-change"));
      forgetFailures();
    } catch (error) {
      actions.failures.set(payload.key, payload.key ? `${payload.key}: ${error.message}` : error.message);
    }
    actions.running--;
    showActions(output, actions);
    if (!result && field) showResultIn(output, field);
    if (result && !actions.running && !actions.failures.size) {
      output.textContent = `${operation}しました。` + (result.warning ?? "");
      output.classList.toggle("settings-long-result", Boolean(result.warning));
    }
    const form = output.closest(".settings-temporary-form");
    if (form?.contains(document.activeElement) && output.classList.contains("settings-long-result")) {
      output.parentElement.scrollIntoView({block: "nearest"});
    }
    try {
      await reloadSaved([host], payload, result);
    } finally {
      actions.unsettled--;
    }
    return Boolean(result);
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
  document.getElementById("settings-no-matches").hidden = !needle || !entries.get("")?.data || count > 0;
}

function refreshCandidateError(row) {
  const value = row.inputs[0].value.trim();
  const candidates = value.split(",").map(token => token.trim());
  const missing = ["claude", "codex"].filter(engine => !candidates.some(token => token.startsWith(engine + ":")));
  const message = value && missing.length && rowDirty(row)
    ? row.candidateError.replace(missingCandidates, `に${missing.join("と")}の候補がありません`)
    : "";
  if (row.result.textContent === message) return;
  row.result.setAttribute("role", message ? "alert" : "status");
  row.result.textContent = message;
}

function updateUnsaved() {
  for (const record of view.records()) {
    const rows = record.collect();
    const unsaved = rows.some(rowDirty);
    const savable = rows.some(rowSavable);
    record.submit.setAttribute("aria-disabled", String(!savable));
    showSaving(record);
    for (const row of rows) {
      if (row.candidateError) refreshCandidateError(row);
      else if (!rowDirty(row) && row.result.getAttribute("role") === "alert") row.result.textContent = "";
      if (row.editingError) {
        const error = [row.otherNotes, !rowDirty(row) && row.editingError].filter(Boolean).join(" ");
        if (row.note.textContent !== error) row.note.textContent = error;
        row.note.hidden = !error;
      }
    }
    if (savable && !rows.some(row => row.pending) && record.outcome.getAttribute("role") === "status") record.outcome.textContent = "";
    record.unsaved.hidden = !unsaved;
    syncDraftOffer(record);
  }
}

function afterRender() {
  filterSettings();
  updateUnsaved();
}

bindSearchScopeTooltip(search);
search.addEventListener("input", () => {
  writeSearch(search);
  filterSettings();
});
document.getElementById("settings-search-clear").addEventListener("click", () => {
  search.value = "";
  writeSearch(search);
  filterSettings();
  search.focus();
});
content.addEventListener("input", ({target}) => {
  const row = view.allRows().find(({inputs}) => inputs.includes(target));
  if (row) {
    storeRowDraft(row);
    if (row.result.textContent.startsWith("保存しました。")) row.result.textContent = "";
  }
  updateUnsaved();
});
content.addEventListener("change", updateUnsaved);

function restoreSettingsFromUrl() {
  if (document.body.dataset.screen !== "settings") return;
  const query = new URLSearchParams(location.search);
  search.value = query.get("q") ?? "";
  if (query.has("group")) view.setActiveGroup(query.get("group"));
  if (entries.get("")?.data) filterSettings();
}

async function refreshSettings() {
  if (document.hidden) return;
  await Promise.all(names.map(name => loadHost(name, {background: true, fresh: true})));
}

function init() {
  document.addEventListener("atk-screen-change", ({detail}) => {
    if (detail === "settings") view.syncConnections({fresh: true});
    else view.closeItems();
  });
  resyncWhenVisible(() => view.syncConnections({fresh: true}));
  document.addEventListener("atk-observation", ({detail}) => {
    if (detail.kind === "settings") void loadHost(detail.host, {background: true, fresh: true});
    if (detail.kind === "hosts" || detail.kind === "resync") void refreshSettings();
  });
  restoreSettingsFromUrl();
  window.addEventListener("popstate", restoreSettingsFromUrl);
  setInterval(() => void refreshSettings(), 30_000);
  setHosts(INITIAL_HOSTS);
  for (const host of names) if (host) void loadHost(host);
  return loadHost("", {preload: true}).then(() => {
    if (entries.get("").state === "ready") void loadHost("", {background: true});
  });
}

registerScreen("settings", {init});
