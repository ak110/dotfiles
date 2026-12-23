import {bindSearchScopeTooltip, INITIAL_HOSTS, orderedHosts, BASE_PATH, readFailure, recordUpdateSuccess, requireAnswer, setDisplayedReadError, unansweredText} from "./common.js";
import {writeRequest} from "./write_request.js";
import {registerScreen} from "./shell.js";
import {isProtectionSetting, rowDirty, rowSavable, storeRowDraft, withSaved} from "./settings_parts.js";
import {createSettingsView} from "./settings_view.js";

const content = document.getElementById("settings-content");
const navigation = document.getElementById("settings-nav");
const search = document.getElementById("settings-search");
const PENDING_REASON = "設定を取得中です。少し待ってから再取得してください。";
const LEGACY_REASON = "SSH先のatkが旧バージョンのため取得できません。SSH先のatkを更新してください。";


// ホストごとの取得結果。stateはloading・ready・errorで、取得に失敗しても前回の値（data）は残す。  pyfltr: allow-comment
const entries = new Map([["", {state: "loading"}]]);
let names = [""];
// ホストごとに保存要求を直列にし、同じ項目へ続けた保存を送った順に反映する。  pyfltr: allow-comment
const queues = new Map();
const reads = new Map();

const view = createSettingsView({
  content, navigation,
  actions: {save: saveRows, run: runAction, retryHost: host => void loadHost(host, {retry: true}), reload: () => loadHost("", {fresh: true}), changed: afterRender},
});

function render() {
  view.render({names, entries});
}

async function request(host, {payload, selection, preload = false, wait = false, retry = false} = {}) {
  const parameters = new URLSearchParams();
  if (host) parameters.set("host", host);
  if (selection) parameters.set("selection", "1");
  if (wait) parameters.set("wait", "1");
  if (retry) parameters.set("retry", "1");
  const query = parameters.size ? "?" + parameters : "";
  const unanswered = () => {
    throw new Error(payload ? unansweredText("保存できた", "入力は残っています。もう一度保存してください。") : "設定を取得できません。");
  };
  const url = BASE_PATH + "/api/settings" + query;
  // SSH先の共有設定とprocess-loopのサービスは、サーバーが最大370秒待ってから理由を返す。 pyfltr: allow-comment
  const response = await (payload ? writeRequest(url, {
    timeoutMs: 400_000,
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
  }) : fetch(url, {
    headers: preload ? {"X-Atk-Preload": "1"} : {}, signal: AbortSignal.timeout(wait ? 115_000 : 45_000),
  })).then(requireAnswer).catch(unanswered);
  const data = await response.json().catch(() => response.ok ? unanswered() : {error: `サーバーが処理できませんでした（HTTP ${response.status}）。`});
  if (!response.ok) {
    const invalid = response.status === 400 && isProtectionSetting(payload?.key) && data.error;
    const error = new Error(invalid ? data.error : data.next_action ? `${data.error.replace(/。$/, "")}。${data.next_action}` : data.error);
    error.status = response.status;
    throw error;
  }
  return data;
}

async function readRemote(host, retry) {
  if (retry) await writeRequest(BASE_PATH + "/api/settings/refresh?host=" + encodeURIComponent(host), {method: "POST"});
  const data = await request(host, {selection: true, retry});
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

// 同じホストの取得が進行中なら合流し、取得の結果だけを画面へ反映する。取得できた時だけtrueで終わる。  pyfltr: allow-comment
function loadHost(host, {preload = false, retry = false, background = false, fresh = false} = {}) {
  if (reads.has(host)) {
    const current = reads.get(host);
    return fresh || retry ? current.then(() => loadHost(host, {fresh, retry})) : current;
  }
  const entry = entries.get(host);
  if (!entry) return Promise.resolve();
  if (!background || entry.state === "error") {
    // 失敗から読み直す間は、再取得の操作か自動の読み直しかによらず、失敗の行とボタンを残して処理中として示す。 pyfltr: allow-comment
    const retrying = entry.state === "error" || Boolean(entry.retrying);
    entries.set(host, {...entry, state: entry.data && !retry ? entry.state : "loading", retrying});
  }
  const read = (async () => {
    try {
      const data = host ? await readRemote(host, retry) : await readLocal(background, preload);
      if (!entries.has(host)) return;
      if (!data) {
        // 取得待ちで戻ったら、失敗から読み直していた処理中の表示を解き、もう一度押せる行に戻す。 pyfltr: allow-comment
        const current = entries.get(host);
        if (current.retrying) entries.set(host, {...current, state: "error", retrying: false, reason: PENDING_REASON});
        return;
      }
      entries.set(host, {state: "ready", data});
      if (!host) {
        if (background && entry.data && JSON.stringify(entry.data.repositories) !== JSON.stringify(data.repositories)) {
          document.dispatchEvent(new Event("atk-repository-settings-change"));
        }
        recordUpdateSuccess("settings", "refresh");
        if (setHosts(data.hosts)) for (const name of names) if (name) void loadHost(name);
      }
      return true;
    } catch (error) {
      if (!entries.has(host)) return;
      const previous = entries.get(host);
      entries.set(host, {...previous, state: "error", retrying: false, reason: error.message || "設定を取得できません。"});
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

// 保存の後に読み直す。読み直しが終わっていないホストは、古い値へ戻さないよう前の取得結果を保存した値に合わせる。  pyfltr: allow-comment
async function reloadSaved(hosts, payload, result) {
  const loaded = await Promise.all(hosts.map(host => loadHost(host, {fresh: true})));
  const stale = result ? hosts.filter((host, index) => !loaded[index] && entries.get(host)?.data) : [];
  if (!stale.length) return;
  for (const host of stale) {
    const entry = entries.get(host);
    entries.set(host, {...entry, data: withSaved(entry.data, payload, result.public_value)});
  }
  render();
}

async function readLocal(background, preload) {
  try {
    return await request("", {preload});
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

// pyfltr: allow-comment 保存中と保存の結果は保存ボタンの横の欄に短く出し、後続の行を押し出さない。失敗だけは原因の行の下に出す。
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
  if (active && record.block?.contains(active) && active.matches("button")) result.scrollIntoView({block: "nearest"});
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
      let message, warning, result;
      let failed = false;
      try {
        result = await request(row.host, {payload: {...payload, ...(payload.action === "set" ? {expected: row.expected} : {})}});
        warning = result.warning;
        // 送る指定（here、ユーザー@ホスト）と表示する名前が違うため、読み直す前の表示には選んだ名前を使う。 pyfltr: allow-comment
        if (payload.operation === "publisher") result = {...result, public_value: submitted[0]};
        if (!row.host && payload.action === "repo") document.dispatchEvent(new Event("atk-repository-settings-change"));
      } catch (error) {
        failed = true;
        // 複数の項目を一度に保存した時は、どの項目の失敗かを示す。 pyfltr: allow-comment
        const names = rows.length > 1 ? row.changedNames?.() : "";
        message = names ? `${names}を保存できません。${error.message}` : error.message;
      }
      await reloadSaved(row.peers ?? [row.host], payload, result);
      if (row.pending !== save) return;
      row.pending = null;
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

async function runAction(host, payload, output, successMessage = "保存しました。") {
  output.setAttribute("role", "status");
  output.replaceChildren(progressText("保存中"));
  return enqueue(host, async () => {
    let result;
    try {
      result = await request(host, {payload});
      if (!host && payload.action === "repo") document.dispatchEvent(new Event("atk-repository-settings-change"));
      output.textContent = successMessage + (result.warning ?? "");
      output.classList.toggle("settings-long-result", Boolean(result.warning));
    } catch (error) {
      output.classList.add("settings-long-result");
      output.setAttribute("role", "alert");
      output.textContent = error.message;
    }
    const form = output.closest(".settings-temporary-form");
    if (form?.contains(document.activeElement) && output.classList.contains("settings-long-result")) {
      output.parentElement.scrollIntoView({block: "nearest"});
    }
    await reloadSaved([host], payload, result);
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
    // pyfltr: allow-comment 変更が無い間と保存中は押せない。入力を保存済みの値へ戻すと再び押せなくなる。
    record.submit.setAttribute("aria-disabled", String(!savable));
    showSaving(record);
    // pyfltr: allow-comment 入力を保存済みの値へ戻した行の古い失敗は、もう当てはまらないため消す。
    for (const row of rows) {
      if (row.candidateError) refreshCandidateError(row);
      else if (!rowDirty(row) && row.result.getAttribute("role") === "alert") row.result.textContent = "";
    }
    if (savable && !rows.some(row => row.pending) && record.outcome.getAttribute("role") === "status") record.outcome.textContent = "";
    record.unsaved.hidden = !unsaved;
    if (!unsaved) record.draftNotice?.hide();
  }
}

function afterRender() {
  filterSettings();
  updateUnsaved();
}

bindSearchScopeTooltip(search);
search.addEventListener("input", filterSettings);
document.getElementById("settings-search-clear").addEventListener("click", () => {
  search.value = "";
  filterSettings();
  search.focus();
});
content.addEventListener("input", ({target}) => {
  const row = view.allRows().find(({inputs}) => inputs.includes(target));
  if (row) storeRowDraft(row);
  updateUnsaved();
});
content.addEventListener("change", updateUnsaved);

function restoreSettingsFromUrl() {
  if (document.body.dataset.screen !== "settings") return;
  const group = new URLSearchParams(location.search).get("group");
  if (!group) return;
  view.setActiveGroup(group);
  if (entries.get("")?.data) filterSettings();
}

async function refreshSettings() {
  if (document.hidden) return;
  await Promise.all(names.map(name => loadHost(name, {background: true})));
}

function init() {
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
    // 起動後に他の画面やCLIで変えた設定も、先読みの表示を待たせずに取り込む。  pyfltr: allow-comment
    if (entries.get("").state === "ready") void loadHost("", {background: true});
  });
}

registerScreen("settings", {init});
