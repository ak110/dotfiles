import {bindSearchScopeTooltip, INITIAL_HOSTS, orderedHosts, BASE_PATH, RESENDING, hurryReads, recordUpdateSuccess, recoverRead, requireAnswer, resyncWhenVisible, retryReadsNow, setDisplayedReadError, withNextAction} from "./common.js";
import {clearSuccess, notifySuccess} from "./notice.js";
import {writeResult} from "./operation.js";
import {settleAnswer, writeRequest} from "./write_request.js";
import {registerScreen, writeSearch} from "./shell.js";
import {changesRepositoryField, focusedField, hostLabel, isProtectionSetting, joinList, keepsFailure, readFailing, returnResult, rowDirty, rowSavable, showResultIn, storeRowDraft, syncDraftOffer, withSaved} from "./settings_parts.js";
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

function send(host, payload, operation, onResend) {
  const query = host ? "?" + new URLSearchParams({host}) : "";
  return settleAnswer(writeRequest(BASE_PATH + "/api/settings" + query, {
    timeoutMs: 400_000, onResend,
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
  }), {action: `${operation}でき`, check: `${["保存", "追加"].includes(operation) ? "入力は残っています。" : ""}もう一度${operation}してください。`});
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
  writeResult(record.outcome, message, "progress");
}

function missingEngines(value) {
  const candidates = joinList(value).split(",");
  return ["claude", "codex"].filter(engine => !candidates.some(token => token.startsWith(engine + ":"))).join("と");
}

function showSaved(row, message, failed, {name, warning = "", single, refusal, submitted} = {}) {
  returnResult(row.result);
  row.candidateError = failed && row.stageControls && refusal?.code === "missing_candidates"
    ? {message, missing: missingEngines(submitted[0]), nextAction: refusal.next_action} : null;
  if (failed) {
    writeResult(row.result, message, "error");
    if (row.element.dataset.temporaryKey && document.activeElement === row.item.submit && row.inputs.length) {
      row.inputs[0].focus({preventScroll: true});
      const pane = row.element.closest("[data-notice-area]");
      const gap = parseFloat(getComputedStyle(pane).fontSize) / 2;
      const warning = row.result.getBoundingClientRect();
      const center = warning.top + (warning.height - pane.clientHeight) / 2;
      pane.scrollTop += Math.min(center, row.inputs[0].getBoundingClientRect().top - gap) - pane.getBoundingClientRect().top;
      return;
    }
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
  writeResult(row.result, "");
  row.item.saved.push({name: name || hostLabel(row.host), warning});
}

// 1回の保存で送った行の結果がそろってから、保存できた分をまとめて知らせる。 pyfltr: allow-comment(判断の理由)
function finishSaving(record) {
  const rows = record.collect();
  if (rows.some(row => row.pending)) return;
  writeResult(record.outcome, "");
  const saved = record.saved.splice(0);
  if (!saved.length) return;
  // 保存していない行が残る時は、全部を保存できたと読ませない。 pyfltr: allow-comment(判断の理由)
  const partial = rows.some(row => rowDirty(row) || row.result.getAttribute("role") === "alert");
  const names = partial ? `（${[...new Set(saved.map(({name}) => name))].join("、")}）` : "";
  const warning = [...new Set(saved.map(({warning: text}) => text))].join("");
  notifySuccess({key: record.outcome, message: `${record.name}${names}を保存しました。`, warning});
}

function revealResult(result, record) {
  const active = document.activeElement;
  if (active && record.block?.contains(active)) result.scrollIntoView({block: "nearest"});
}

function acceptSaved(row, submitted) {
  row.inputs.forEach((input, index) => {
    if (input.value === submitted[index]) input.value = input.dataset.initialValue;
  });
  storeRowDraft(row);
}

function saveRows(rows) {
  let deadlineConflict = false;
  for (const record of new Set(rows.map(row => row.item))) clearSuccess(record.outcome);
  for (const row of rows) {
    if (!rowSavable(row)) continue;
    // モデル候補は折り返して読ませる欄なので、Enterで入る見えない改行も区切りとして送る。 pyfltr: allow-comment(判断の理由)
    if (entries.get(row.host)?.data?.settings[row.key ?? row.item.key]?.stage) row.inputs[0].value = joinList(row.inputs[0].value);
    const payload = row.payload();
    const edit = row.item.track?.();
    const previous = row.pending;
    const expected = row.expected;
    const submitted = row.inputs.map(input => input.value);
    const save = {payload, values: submitted, changed: row.inputs.map((_input, index) => changesRepositoryField(row, index)), name: row.changedNames?.() || row.savedName};
    row.pending = save;
    row.candidateError = null;
    returnResult(row.result);
    writeResult(row.result, "");
    void enqueue(row.host, async () => {
      const followUp = row.followUp?.(submitted, edit.temporary, deadlineConflict);
      if (followUp && !followUp.payload) {
        edit.finish();
        if (row.pending !== save) return;
        row.pending = null;
        if (followUp.saved) acceptSaved(row, submitted);
        showSaving(row.item);
        if (followUp.saved) showSaved(row, "", false, {name: save.name});
        else if (rows.length === 1) showSaved(row, followUp.reason, true, {single: true});
        finishSaving(row.item);
        updateUnsaved();
        return;
      }
      const request = followUp?.payload ?? payload;
      edit?.check(request);
      const followPrevious = payload.action === "set" && payload.key !== "account_settings";
      if (followPrevious) request.expected = previous?.savedValue === undefined ? expected : previous.savedValue;
      const outcome = await send(row.host, request, "保存", () => {
        if (row.pending === save) writeResult(row.item.outcome, RESENDING, "warning");
      });
      save.conflict = outcome.status === 409;
      if (request.action === "temporary" && save.conflict) deadlineConflict = true;
      let failed = outcome.state !== "done";
      const unknown = outcome.state === "unknown";
      let result = failed ? undefined : outcome.payload;
      const warning = result?.warning;
      let message;
      if (failed) {
        const reason = unknown ? outcome.message : outcome.reason;
        const names = rows.length > 1 ? row.changedNames?.() : "";
        message = names ? `${names}${unknown ? ": " : "を保存できません。"}${reason}` : reason;
      } else {
        if (followPrevious) save.savedValue = result.public_value ?? request.value;
        if (payload.operation === "publisher") result = {...result, public_value: submitted[0]};
        if (!row.host && payload.action === "repo") document.dispatchEvent(new Event("atk-repository-settings-change"));
      }
      await reloadSaved(row.peers ?? [row.host], request, result);
      edit?.finish(request, result);
      if (row.pending !== save) return;
      row.pending = null;
      // 読み直した保存済みの値が、送った値になっている。 pyfltr: allow-comment(判断の理由)
      if (unknown && !rowDirty(row)) {
        failed = false;
      }
      if (!failed) acceptSaved(row, submitted);
      showSaving(row.item);
      if (!save.cancelled || !failed) showSaved(row, message, failed, {name: save.name, warning, single: rows.length === 1, refusal: outcome.payload, submitted});
      finishSaving(row.item);
      updateUnsaved();
    });
  }
  updateUnsaved();
}

function runAction(host, payload, operation, button, {verb = "保存", settled = () => false, removal, ...texts} = {}) {
  return operation.run(button, onResend => enqueue(host, async () => {
    removal?.check(payload);
    const outcome = await send(host, payload, verb, onResend);
    const result = outcome.state === "done" ? outcome.payload : undefined;
    if (result && !host && payload.action === "repo") document.dispatchEvent(new Event("atk-repository-settings-change"));
    await reloadSaved([host], payload, result);
    const saved = outcome.state === "unknown" && settled() ? {state: "done", payload: {}} : outcome;
    removal?.finish(payload, result);
    return saved;
  }), {done: () => `${verb}しました。`, ...texts});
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
  const value = joinList(row.inputs[0].value);
  const missing = missingEngines(value);
  const refused = row.candidateError;
  const message = !value || !missing || !rowDirty(row) ? ""
    : missing === refused.missing ? refused.message
      : withNextAction(`${missing}の候補がありません`, refused.nextAction);
  if (row.result.textContent === message) return;
  writeResult(row.result, message, "error");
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
      else if (!rowDirty(row) && !keepsFailure(row) && row.result.getAttribute("role") === "alert") writeResult(row.result, "");
      if (row.editingError) {
        const error = [row.otherNotes, !rowDirty(row) && row.editingError].filter(Boolean).join(" ");
        if (row.note.textContent !== error) row.note.textContent = error;
        row.note.hidden = !error;
      }
    }
    record.unsaved.hidden = !unsaved;
    record.changed?.();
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
  const row = view.records().flatMap(record => record.collect()).find(({inputs}) => inputs.includes(target));
  if (row) {
    storeRowDraft(row);
    if (row.result.textContent.startsWith("保存しました。")) writeResult(row.result, "");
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
    // 先読みの間に知らせが届いていれば、待っている読み直しが最新の値を取る。 pyfltr: allow-comment(判断の理由)
    if (entries.get("").state === "ready" && !follows.has("")) void loadHost("", {background: true});
  });
}

registerScreen("settings", {init});
