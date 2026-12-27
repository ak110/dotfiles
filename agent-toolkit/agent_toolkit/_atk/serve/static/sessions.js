import {bindSearchScopeTooltip, contentShown, equalNodes, formatDisplayTime, holdWhilePressed, identifierElement, keepEqualNodes, readFailure, showKeptLoading} from "./common.js";
import {
  BASE_PATH, diagnostic, connectEvents, handleSseMessage, isSelected, placeNodes, renderList, renderWarnings,
  resyncWhenVisible, timedFetch, beginOperation, recordUpdateSuccess, setUpdateError, createReadRecovery, setDisplayedReadError
} from "./common.js";
import {decorateWiReferences} from "./wi_reference.js";
import {keptResponse} from "./kept_reads.js";
import {MISSING_REASON, createSessionDetail} from "./sessions_detail.js";
import {registerScreen, restoreSearch, writeSearch} from "./shell.js";
import {isPlainPrimaryClick} from "./wi_state.js";

const ENGINE_LABELS = { claude: "Claude Code", codex: "Codex" };

function sessionDiagnostic(entry, reason) {
  return diagnostic("セッション", entry.host, `${ENGINE_LABELS[entry.engine] || entry.engine} / ${entry.path}`, reason);
}
let sessions = [];
let listLoaded = false;
let selected = null;
let queryText = "";
let visibleLimit = 100;
let filterTimer = null;
let fullTextMatches = null;
let fullTextRequest = null;
let fullTextStatus = "";
let searchInterrupted = false;
const expandedKeys = new Set();
const rowPlacers = new WeakMap();
let listEl = null;
let heldByPress = null;
let warningsEl = null;
let filterEl = null;


function sessionKey(entry) {
  return JSON.stringify([entry.host, entry.engine, entry.path]);
}

function matchesFilter(entry) {
  if (!queryText) return true;
  if (fullTextMatches) return fullTextMatches.has(sessionKey(entry));
  return matchesMetadata(entry);
}

function matchesMetadata(entry) {
  const haystack = [entry.host, entry.cwd, entry.first_user_message, entry.session_id, entry.path, entry.label]
    .filter((value) => typeof value === "string")
    .join(" ")
    .toLowerCase();
  return haystack.includes(queryText);
}

function treeRows() {
  const byPath = new Map(sessions.map(entry => [JSON.stringify([entry.host, entry.path]), entry]));
  const children = new Map();
  const roots = [];
  for (const entry of sessions) {
    const parent = entry.parent_path && byPath.get(JSON.stringify([entry.host, entry.parent_path]));
    if (!parent || parent === entry) roots.push(entry);
    else {
      const key = sessionKey(parent);
      if (!children.has(key)) children.set(key, []);
      children.get(key).push(entry);
    }
  }
  const hasMatch = (entry, visiting = new Set()) => {
    const key = sessionKey(entry);
    if (visiting.has(key)) return false;
    visiting.add(key);
    return matchesFilter(entry) || (children.get(key) || []).some(child => hasMatch(child, new Set(visiting)));
  };
  const rows = [];
  const walk = (entry, level, visiting = new Set()) => {
    const key = sessionKey(entry);
    if (visiting.has(key) || !hasMatch(entry)) return;
    visiting.add(key);
    rows.push({entry, level, childCount: (children.get(key) || []).length});
    if (expandedKeys.has(key) || queryText) {
      for (const child of children.get(key) || []) walk(child, level + 1, new Set(visiting));
    }
  };
  for (const root of roots) walk(root, 1);
  return rows;
}

function isSelectedSession(entry) {
  return isSelected(selected, entry);
}

function showSessionList({focus = false} = {}) {
  document.getElementById("sessions-app").dataset.view = "list";
  if (focus) (listEl.querySelector('[aria-current="true"]') ?? filterEl).focus();
}

function renderSessions() {
  if (heldByPress(renderSessions)) return;
  const rows = treeRows();
  const focused = listEl.contains(document.activeElement) ? document.activeElement : null;
  const focusedKey = focused?.closest("[data-key]")?.dataset.key;
  const bounds = focused?.getBoundingClientRect();
  const wasVisible = bounds && bounds.bottom > filterEl.getBoundingClientRect().bottom && bounds.top < innerHeight;
  if (focusedKey && rows.length > visibleLimit) {
    visibleLimit = Math.max(visibleLimit, rows.findIndex(({entry}) => sessionKey(entry) === focusedKey) + 1);
  }
  renderList(listEl, rows.slice(0, visibleLimit), ({entry}) => sessionKey(entry), ({entry, level, childCount}, existing) => {
    const key = sessionKey(entry);
    let row = existing;
    if (!row) {
      row = document.createElement("div");
      row.className = "session-tree-row ui-indent";
    }
    row.setAttribute("role", "listitem");
    row.setAttribute("aria-level", String(level));
    row.dataset.depth = String(level - 1);
    const compact = !childCount || !(expandedKeys.has(key) || queryText);
    row.dataset.compact = String(compact);
    let item = row.querySelector(".session-item");
    if (!item) {
      item = document.createElement("a");
      item.className = "session-item pane-item";
    }
    item.dataset.host = entry.host;
    item.dataset.engine = entry.engine;
    item.dataset.path = entry.path;
    item.href = `${BASE_PATH}/sessions?${new URLSearchParams({host: entry.host, engine: entry.engine, path: entry.path})}`;
    if (isSelectedSession(entry)) item.setAttribute("aria-current", "true");
    else item.removeAttribute("aria-current");

    const cwd = document.createElement("div");
    cwd.className = "session-cwd pane-item-title";
    const labelText = entry.label;
    const directory = (entry.cwd ?? "").split(/[\\/]+/).filter(Boolean).slice(-2).join("/");
    const time = formatDisplayTime(entry.started_at);
    cwd.textContent = labelText || directory || entry.cwd || "作業ディレクトリ不明";
    if (compact && !labelText && directory) {
      const path = document.createElement("bdi");
      path.textContent = directory;
      cwd.classList.add("session-directory");
      cwd.replaceChildren(path);
    }
    item.title = [labelText, entry.cwd, entry.host, time].filter(Boolean).join(" — ");

    const meta = document.createElement("div");
    meta.className = "session-meta pane-item-meta";
    const host = document.createElement("span");
    host.className = "session-host identifier";
    const hostName = entry.host ?? "";
    if (compact && hostName.length > 4) {
      const head = document.createElement("span");
      const tail = document.createElement("span");
      head.textContent = hostName.slice(0, -4);
      tail.textContent = hostName.slice(-4);
      host.append(head, tail);
    } else host.textContent = hostName;
    const startedAt = identifierElement(time);
    meta.append(host, startedAt);
    const rest = [meta];
    if (entry.warning) {
      const warning = document.createElement("div");
      warning.className = "session-warning";
      warning.textContent = sessionDiagnostic(entry, entry.warning);
      rest.push(warning);
    }
    let toggle = row.querySelector(".session-tree-toggle, .session-tree-leaf");
    if (childCount) {
      if (!toggle || toggle.tagName !== "BUTTON") {
        toggle?.remove();
        toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "session-tree-toggle button-icon browse-icon-action";
        toggle.innerHTML = '<svg class="app-icon" aria-hidden="true"><use href="#icon-chevron-down"></use></svg>';
        toggle.addEventListener("click", () => {
          if (expandedKeys.has(key)) expandedKeys.delete(key);
          else expandedKeys.add(key);
          renderSessions();
          listEl.querySelector(`[data-key="${CSS.escape(key)}"] .session-tree-toggle`)?.focus();
        });
        row.append(toggle);
      }
      const expanded = expandedKeys.has(key) || Boolean(queryText);
      const label = expanded ? "子セッションを折り畳む" : "子セッションを展開する";
      toggle.setAttribute("aria-label", label + ": " + cwd.textContent);
      toggle.dataset.tooltip = label;
      toggle.setAttribute("aria-expanded", String(expanded));
      toggle.hidden = Boolean(queryText);
    } else if (!toggle || toggle.tagName === "BUTTON") {
      toggle?.remove();
      toggle = document.createElement("span");
      toggle.className = "session-tree-leaf";
      toggle.setAttribute("aria-hidden", "true");
      row.append(toggle);
    }
    let placed = false;
    const place = title => {
      const separated = title.classList.contains("pane-item-head");
      if (separated && compact) title.dataset.joined = "";
      else delete title.dataset.joined;
      const action = document.createElement("span");
      action.className = "pane-item-title session-open-action";
      action.textContent = "セッションを開く";
      if (separated) item.setAttribute("aria-label", `${action.textContent}: ${labelText}`);
      else item.removeAttribute("aria-label");
      const [name] = equalNodes(row.querySelectorAll(":scope > .session-cwd, .session-item > .session-cwd"), [title]);
      keepEqualNodes(item, [separated ? action : name, ...rest]);
      placeNodes(row, [...(separated ? [name] : []), item, toggle]);
      placed = true;
    };
    rowPlacers.set(row, place);
    if (labelText) {
      decorateWiReferences(cwd, {beforeLink: () => {
        cwd.classList.add("pane-item-head");
        // 前の描画の題名が残っている行も、最後の描画の内容で並べる。 pyfltr: allow-comment(外部制約)
        if (placed) rowPlacers.get(row)(cwd);
      }});
    }
    place(cwd);
    return row;
  });
  document.getElementById("sessions-empty").hidden = !listLoaded || rows.length !== 0;
  const empty = document.getElementById("sessions-empty");
  const searchStatus = document.getElementById("sessions-search-status");
  searchStatus.textContent = fullTextStatus;
  searchStatus.hidden = !fullTextStatus;
  document.getElementById("sessions-restart-search").hidden = !searchInterrupted;
  if (fullTextStatus) empty.hidden = true;
  empty.querySelector("p").textContent = sessions.length === 0
    ? "ユーザーの発話を含むセッション記録はまだありません。"
    : "一致するセッションはありません。";
  empty.querySelector("button").hidden = !queryText;
  document.getElementById("sessions-sentinel").hidden = rows.length <= visibleLimit;
  if (wasVisible && listEl.contains(document.activeElement)) document.activeElement.scrollIntoView({block: "nearest"});
}

function coalesced(run, operation = null) {
  let inFlight = null;
  let pending = null;
  return ({trigger = "resync", notify_delay_ms: notifyDelay, timing = {}} = {}) => {
    if (!pending) pending = {receivedAt: performance.now(), trigger, notifyDelay, timing};
    if (inFlight) return inFlight;
    inFlight = (async () => {
      try {
        while (pending) {
          const current = pending;
          pending = null;
          const measured = operation ? beginOperation("sessions", operation, {
            startedAt: current.receivedAt, trigger: current.trigger,
            ...(Number.isFinite(current.notifyDelay) ? {notify_delay_ms: current.notifyDelay} : {}),
          }) : null;
          let outcome = "ok";
          try {
            await run(measured ? measured.timing : current.timing);
          } catch (error) {
            outcome = "error";
            throw error;
          } finally {
            measured?.end(outcome);
          }
        }
      } finally {
        inFlight = null;
      }
    })();
    return inFlight;
  };
}

function payloadNotifyDelay(payload) {
  return Number.isFinite(payload?.published_at_ms) ? Date.now() - payload.published_at_ms : undefined;
}

const loadList = coalesced(fetchList);
let selectionCheck = null;
let remoteRetry;
const remoteFailures = new Map();

function showListWarnings(warnings) {
  const failed = new Set(warnings.filter(warning => warning.retryable === "true").map(warning => warning.host));
  renderWarnings(warningsEl, warnings.filter(warning => warning.retryable !== "true").map(warning =>
    diagnostic("セッション", warning.host, warning.path || warning.root || "記録一覧", warning.reason)));
  clearTimeout(remoteRetry);
  for (const host of remoteFailures.keys()) {
    if (!failed.has(host)) {
      remoteFailures.delete(host);
      setUpdateError("sessions", `host:${host}`);
    }
  }
  if (!failed.size) return;
  let delay = 30_000;
  for (const host of failed) {
    const attempts = (remoteFailures.get(host) ?? 0) + 1;
    remoteFailures.set(host, attempts);
    delay = Math.min(delay, 1500 * 2 ** Math.min(5, attempts - 1));
    setUpdateError("sessions", `host:${host}`, `${host}のセッション一覧を取得できません。`, loadList, {settle: true});
  }
  remoteRetry = setTimeout(() => void loadList(), delay);
}

let keptMark;
let keptListShown;

async function showKeptList() {
  try {
    const payload = await (await keptResponse(BASE_PATH + "/api/sessions/list")).json();
    if (listLoaded) return;
    contentShown("sessions", {kept: true});
    sessions = payload.sessions;
    renderSessions();
    document.getElementById("sessions-list-loading").hidden = true;
    keptMark = showKeptLoading(filterEl.parentElement, "セッション一覧を読み込み中");
  } catch {
    // 前回の内容がなければ、続く応答で出す。 pyfltr: allow-comment(判断の理由)
  }
}

async function fetchList(timing = {}) {
  try {
    const response = await (timedFetch("sessions", BASE_PATH + "/api/sessions/list", {}, timing));
    if (!response.ok) throw new Error(`一覧を取得できません (${response.status})`);
    const payload = await (response.json());
    contentShown("sessions");
    const previousSessions = sessions;
    const previousKeys = new Set(sessions.map(sessionKey));
    const hadMetadataMatch = queryText && sessions.some(matchesMetadata);
    const warnings = payload.warnings || [];
    showListWarnings(warnings);
    const failed = new Set(warnings.filter(warning => warning.retryable !== undefined).map(warning => warning.host));
    sessions = [...(payload.sessions || []), ...sessions.filter(entry => failed.has(entry.host))];
    const hasMetadataMatch = queryText && sessions.some(matchesMetadata);
    if (!searchInterrupted && hasMetadataMatch) cancelFullTextSearch();
    const currentKeys = new Set(sessions.map(sessionKey));
    const listChanged = currentKeys.size !== previousKeys.size || [...currentKeys].some(key => !previousKeys.has(key));
    for (const key of expandedKeys) if (!currentKeys.has(key)) expandedKeys.delete(key);
    if (selected && previousKeys.has(sessionKey(selected)) && !currentKeys.has(sessionKey(selected))) {
      // 一覧から外れても記録が消えたとは限らない。
      // Codexのアーカイブと解除は記録のパスを変え、一覧は件数の上限で古い記録を外す。 pyfltr: allow-comment(外部制約)
      const previous = previousSessions.find(entry => isSelectedSession(entry));
      const moved = previous?.session_id ? sessions.filter(entry => entry.host === previous.host
        && entry.engine === previous.engine && entry.session_id === previous.session_id) : [];
      if (moved.length === 1) detail.followPath(moved[0].path);
      selectionCheck = refreshSelectedDetail(timing);
    }
    if (!listLoaded) detail.initialListReady();
    listLoaded = true;
    if (pendingFamily.size) {
      const changed = sessions.some(item => pendingFamily.has(sessionKey(item)) && changesSelectedFamily(item));
      pendingFamily.clear();
      if (changed) void refreshFromRecord({trigger: "sse"});
    }
    recordUpdateSuccess("sessions", "list");
    const searched = fullTextMatches !== null || fullTextRequest !== null;
    if (!searchInterrupted && queryText && !hasMetadataMatch && (hadMetadataMatch || (searched && listChanged))
        && queryText === filterEl.value.trim().toLowerCase()) {
      void applySessionFilter();
    } else {
      renderSessions();
    }
  } catch (error) {
    if (error.name !== "AbortError") setDisplayedReadError("sessions", "list", "セッション一覧を取得できません。", loadList, {shown: listLoaded || keptMark !== undefined});
  } finally {
    await keptListShown;
    document.getElementById("sessions-list-loading").hidden = true;
    keptMark?.remove();
  }
}

function clearMissingSelection(target) {
  const message = `選択したセッション記録は見つかりません。${MISSING_REASON} ${sessionDiagnostic(target, "")}`;
  const listStatus = document.getElementById("sessions-selection-status");
  const detailStatus = document.getElementById("session-detail-selection-status");
  const focusWasInDetail = document.querySelector("#sessions-app main").contains(document.activeElement);
  selected = null;
  detail.clear();
  listStatus.textContent = detailStatus.textContent = message;
  renderSessions();
  showSessionList();
  if (focusWasInDetail) {
    (window.matchMedia("(width <= 48rem)").matches ? listStatus : detailStatus).focus();
  }
  if (location.pathname.endsWith("/sessions") && location.search) {
    history.replaceState({atkSession: true}, "", location.pathname);
    writeSearch(filterEl);
  }
}

function changesSelectedFamily(message) {
  if (!selected || detail.isChild()) return false;
  const current = sessions.find(item => isSelected(selected, item));
  if (!current || current.parent_path) return false;
  let changed = sessions.find(item => isSelected({host: message.host, engine: message.engine, path: message.path}, item));
  const seen = new Set();
  while (changed?.parent_path && !seen.has(changed.path)) {
    if (changed.host === selected.host && changed.parent_path === selected.path) return true;
    seen.add(changed.path);
    changed = sessions.find(item => item.host === changed.host && item.path === changed.parent_path);
  }
  return false;
}

const detail = createSessionDetail({ENGINE_LABELS, sessionDiagnostic, formatTime: formatDisplayTime, getSessions: () => sessions, onSelect: (value) => {
  selected = value;
  document.getElementById("sessions-app").dataset.view = "detail";
  document.getElementById("sessions-selection-status").textContent = "";
  document.getElementById("session-detail-selection-status").textContent = "";
  renderSessions();
}, onMove: (value) => {
  selected = value;
  renderSessions();
}, onMissing: clearMissingSelection});
const openSession = (...args) => detail.openSession(...args);
const refreshSelectedDetail = (...args) => detail.refreshSelectedDetail(...args);

const refreshFromRecord = coalesced(refreshSelectedDetail, "record-reload");
const pendingFamily = new Set();
const SSE_MESSAGE_HANDLERS = {
  observation: payload => document.dispatchEvent(new CustomEvent("atk-observation", {detail: payload})),
  refresh: (payload) => { void resyncFromServer({trigger: "sse", notify_delay_ms: payloadNotifyDelay(payload)}); },
  record: (message) => {
    if (isSelected(selected, message) || changesSelectedFamily(message)) {
      void refreshFromRecord({trigger: "sse", notify_delay_ms: payloadNotifyDelay(message)});
    } else if (!listLoaded && selected && selected.host === message.host) {
      pendingFamily.add(sessionKey(message));
    }
  },
};

const INITIAL_SUBSCRIBE_WAIT_MS = 300;
let initialLoadStarted = false;
let initialDetail = null;
let resolveFirstSubscription = () => {};
const firstSubscription = new Promise(resolve => { resolveFirstSubscription = resolve; });

function subscribeEvents() {
  connectEvents("sessions", {
    subscribed: () => {
      document.dispatchEvent(new CustomEvent("atk-observation", {detail: {kind: "resync"}}));
      if (!initialLoadStarted) {
        resolveFirstSubscription();
        return;
      }
      void resyncFromServer();
    },
    message: (event) => handleSseMessage(event, SSE_MESSAGE_HANDLERS),
  });
}

const resyncFromServer = coalesced(async (timing) => {
  selectionCheck = null;
  await loadList({timing});
  const check = selectionCheck;
  selectionCheck = null;
  if (initialDetail) await initialDetail;
  await (check ?? refreshSelectedDetail(timing));
}, "external-reload");

function cancelFullTextSearch(keepMatches = false) {
  fullTextRequest?.abort();
  fullTextRequest = null;
  if (!keepMatches) fullTextMatches = null;
  fullTextStatus = "";
  searchInterrupted = false;
}

function stopSearchOnLeave() {
  clearTimeout(filterTimer);
  const input = filterEl.value.trim().toLowerCase();
  if (!fullTextRequest && input === queryText) return;
  if (input !== queryText) fullTextMatches = null;
  interruptSearch(input);
}

function interruptSearch(input) {
  fullTextRequest?.abort();
  fullTextRequest = null;
  queryText = input;
  searchInterrupted = Boolean(input);
  fullTextStatus = searchInterrupted ? "検索を中断しました。" : "";
  setUpdateError("sessions", "search");
  renderSessions();
}

async function applySessionFilter() {
  const input = filterEl.value.trim().toLowerCase();
  const sameQuery = input === queryText;
  queryText = input;
  const searchBody = queryText && !sessions.some(matchesMetadata);
  const refresh = searchBody && sameQuery && fullTextMatches !== null;
  cancelFullTextSearch(refresh);
  setUpdateError("sessions", "search");
  if (!refresh) visibleLimit = 100;
  if (!searchBody) {
    renderSessions();
    return;
  }
  const request = new AbortController();
  fullTextRequest = request;
  fullTextStatus = "セッション本文を検索しています。";
  renderSessions();
  let targets;
  const matches = new Set();
  const unavailable = new Set();
  const run = createReadRecovery(request.signal, async failures => {
    try {
      const response = await timedFetch("sessions", `${BASE_PATH}/api/sessions/search`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({query: queryText, ...(targets ? {retry: targets} : {})}),
        signal: request.signal, prompt: true,
      });
      if (fullTextRequest !== request) return false;
      if (!response.ok) {
        if (readFailure(response.status) === "temporary") throw new Error();
        fullTextStatus = "セッションを検索できません。";
      } else {
        const payload = await response.json();
        if (fullTextRequest !== request) return false;
        for (const match of payload.matches) matches.add(JSON.stringify(match));
        for (const host of payload.unavailable ?? []) unavailable.add(host);
        fullTextStatus = unavailable.size || (payload.incomplete && !payload.retry) ?
          "検索できない記録があります。" : "";
        targets = payload.retry;
        const retry = targets && Object.keys(targets).length;
        fullTextMatches = refresh && retry ? new Set([...fullTextMatches, ...matches]) : matches;
        if (retry) {
          if (failures) setUpdateError("sessions", "search", "一部のセッションを検索できません。", run);
          renderSessions();
          return true;
        }
      }
      setUpdateError("sessions", "search");
      fullTextRequest = null;
      renderSessions();
      return false;
    } catch {
      if (fullTextRequest !== request) return false;
      setUpdateError("sessions", "search", "セッションを検索できません。", run);
      renderSessions();
      return true;
    }
  });
  await run();
}

function selectedRecordFromUrl() {
  if (!location.pathname.endsWith("/sessions")) return null;
  const params = new URLSearchParams(location.search);
  const [host, engine, path] = ["host", "engine", "path"].map(key => params.get(key));
  return host && ["claude", "codex"].includes(engine) && path ? {host, engine, path} : null;
}

async function init() {
  listEl = document.getElementById("sessions");
  heldByPress = holdWhilePressed(listEl);
  warningsEl = document.getElementById("warnings");
  detail.init();
  filterEl = document.getElementById("sessions-filter");
  bindSearchScopeTooltip(filterEl);
  document.addEventListener("atk-screen-change", () => {
    if (document.body.dataset.screen !== "sessions") stopSearchOnLeave();
  });
  document.getElementById("sessions-restart-search").addEventListener("click", () => {
    filterEl.focus();
    void applySessionFilter();
  });
  filterEl.addEventListener("input", () => {
    writeSearch(filterEl);
    clearTimeout(filterTimer);
    cancelFullTextSearch();
    filterTimer = setTimeout(() => void applySessionFilter(), 300);
  });
  listEl.addEventListener("click", (event) => {
    const item = event.target.closest(".session-item");
    if (!item || !isPlainPrimaryClick(event)) return;
    event.preventDefault();
    openSession(item.dataset.host, item.dataset.engine, item.dataset.path);
  });
  document.getElementById("sessions-menu-btn").addEventListener("click", () => showSessionList({focus: true}));
  document.getElementById("sessions-clear-filter").addEventListener("click", () => {
    filterEl.value = "";
    writeSearch(filterEl);
    clearTimeout(filterTimer);
    void applySessionFilter();
    filterEl.focus();
  });
  new IntersectionObserver(entries => {
    if (entries.some(entry => entry.isIntersecting) && visibleLimit < treeRows().length) {
      visibleLimit += 100;
      renderSessions();
    }
  }, {root: document.querySelector("#sessions-app > aside"), rootMargin: "400px"})
    .observe(document.getElementById("sessions-sentinel"));
  window.addEventListener("popstate", () => {
    if (location.pathname === `${BASE_PATH}/sessions` && restoreSearch(filterEl)) {
      clearTimeout(filterTimer);
      void applySessionFilter();
    }
    const entry = selectedRecordFromUrl();
    const narrow = matchMedia("(width <= 48rem)").matches;
    const shown = !narrow || document.getElementById("sessions-app").dataset.view === "detail";
    if (entry && !(shown && isSelected(entry, selected ?? {}))) {
      void openSession(entry.host, entry.engine, entry.path, [], false);
    } else if (!entry && location.pathname === `${BASE_PATH}/sessions`) {
      showSessionList({focus: narrow});
    }
  });
  const fromUrl = selectedRecordFromUrl();
  if (location.pathname === `${BASE_PATH}/sessions` && restoreSearch(filterEl)) queryText = filterEl.value.trim().toLowerCase();
  keptListShown = showKeptList();
  subscribeEvents();
  await Promise.race([firstSubscription, new Promise(resolve => setTimeout(resolve, INITIAL_SUBSCRIBE_WAIT_MS))]);
  initialLoadStarted = true;
  resyncWhenVisible(resyncFromServer, {focus: false});
  const initialList = loadList();
  initialDetail = fromUrl && !selected
    ? openSession(fromUrl.host, fromUrl.engine, fromUrl.path, [], false, false) : null;
  await initialList;
  const searching = fullTextRequest !== null || fullTextMatches !== null;
  if (queryText && document.body.dataset.screen === "sessions") {
    // 一覧を待つ間に入力した検索は、もう送っている。 pyfltr: allow-comment(判断の理由)
    if (!searching) void applySessionFilter();
  } else if (queryText && !sessions.some(matchesFilter)) interruptSearch(queryText);
  const mobile = window.matchMedia("(width <= 48rem)").matches;
  if (initialDetail) {
    await initialDetail;
    initialDetail = null;
  } else if (!selected && sessions.length > 0 && !mobile) {
    await openSession(sessions[0].host, sessions[0].engine, sessions[0].path, [], false, false);
  }
}

registerScreen("sessions", {init});
