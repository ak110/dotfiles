import {bindSearchScopeTooltip, contentShown, readFailure} from "./common.js";
import {
  BASE_PATH, diagnostic, connectEvents, handleSseMessage, isSelected, renderList, renderWarnings,
  resyncWhenVisible, timedFetch, beginOperation, notifyDelayMs, attachScrollEdges, setUpdateError, createReadRecovery
} from "./common.js";
import {createCurrentRead, responseFailure} from "./current_read.js";
import {createPlanPreview} from "./plans_preview.js";
import {registerScreen, restoreSearch, writeSearch} from "./shell.js";
import {isPlainPrimaryClick} from "./wi_state.js";

let ROOT_DIRS = {};

let files = [];
let listLoaded = false;
const hostStatus = {};
let rootStatus = {};
let visibleFiles = [];
let searchTimer = null;
let searchComplete = true;
let serverSearchKeys = null;
let lastSearchQuery = "";
let lastSearchKeys;
let lastSearchEntries;
const SEARCH_DEBOUNCE_MS = 300;
const SEARCH_SUPERSEDED_RETRIES = 3;
const SEARCH_SUPERSEDED_RETRY_MS = 200;

// `~/.claude/plans/`が数百件規模に達するとフィルタ入力・スクロール・差分更新の件数に比例した処理時間が目立つため、初期
// はフィルタ後の先頭100件のみDOM化し、末尾の番兵が可視範囲に入るたびに100件ずつ拡張する。
// pyfltr: allow-comment(判断の理由)
const VISIBLE_FILES_INITIAL = 100;
const VISIBLE_FILES_STEP = 100;
let visibleLimit = VISIBLE_FILES_INITIAL;
let sentinelObserver = null;


const planPreview = createPlanPreview({
  filePageUrl, openedPageUrl, fileQuery, fileSelectionFromUrl, fileSource, getFiles: () => files, getRootDirs: () => ROOT_DIRS,
  isMobileViewport, refreshFiles, renderFiles, showPlanList,
});

function updateHostState(host, status) {
  if (status === "disconnected" && hostStatus[host] !== status) {
    setUpdateError("plans", `host:${host}`, `${host}のレビューの記録を取得できません。`, () =>
      timedFetch("plans", BASE_PATH + "/api/review-records/retry-host?" + new URLSearchParams({host}), {
        method: "POST", signal: AbortSignal.timeout(10_000),
      }).catch(() => {}), {settle: true});
  } else if (status === "connected" || status === null) {
    setUpdateError("plans", `host:${host}`);
  }
  if (status !== null) {
    hostStatus[host] = status;
  } else if (host in hostStatus) {
    delete hostStatus[host];
    // 外した端末だけを読み直す検索は、断られ続ける。 pyfltr: allow-comment(判断の理由)
    if (document.getElementById("plans-filter").value.trim()) scheduleFullTextSearch();
  }
}

function fileSource(file) { return file.source_id || file.source || ""; }

function fileKey(file) {
  const source = fileSource(file);
  return source ? file.host + "\u0000" + source + "\u0000" + file.path : file.host + "\u0000" + file.path;
}

function fileQuery(host, path, source) {
  const sourceQuery = source ? "&source=" + encodeURIComponent(source) : "";
  return "host=" + encodeURIComponent(host) + "&path=" + encodeURIComponent(path) + sourceQuery;
}

function filePageUrl(host, path, source) {
  return `${BASE_PATH}/wi-processing-lists?${fileQuery(host, path, source)}`;
}

function openedPageUrl(href) {
  const url = new URL(href, location.href);
  const search = document.getElementById("plans-filter").value.trim();
  if (search) url.searchParams.set("q", search);
  return url.href;
}

function isPlanPagePath(pathname) {
  return pathname === `${BASE_PATH}/wi-processing-lists` || pathname === `${BASE_PATH}/plans`;
}

function fileSelectionFromUrl() {
  const currentLocation = globalThis.location;
  if (!currentLocation || !isPlanPagePath(currentLocation.pathname)) return null;
  const query = new URLSearchParams(currentLocation.search);
  const host = query.get("host");
  const path = query.get("path");
  if (!host || !path) return null;
  return {host, path, source: query.get("source") || ""};
}

// 一覧は付属ファイルを出さないため、付属ファイルを開いている間は元の記録を選択中とする。元の記録がない付属ファイルは一覧に出る。
// pyfltr: allow-comment(判断の理由)
function listedSelection() {
  const {host, source, path} = planPreview.selection;
  if (!path || files.some(file => file.host === host && fileSource(file) === source && file.path === path)) return planPreview.selection;
  const suffix = document.getElementById("files").dataset.attachmentSuffixes.split(" ").find(item => path.endsWith(item));
  return suffix ? {host, source, path: path.slice(0, -suffix.length) + ".md"} : planPreview.selection;
}

function isSelectedFile(file) {
  return isSelected(listedSelection(), {host: file.host, source: fileSource(file), path: file.path});
}

function isMobileViewport() {
  return window.matchMedia("(width <= 48rem)").matches;
}

function showPlanList({focus = false} = {}) {
  document.getElementById("plans-app").dataset.view = "list";
  if (focus) {
    const sidebar = document.getElementById("plans-sidebar");
    (sidebar.querySelector('[aria-current="true"]') ?? document.getElementById("plans-filter")).focus();
  }
}

function createFileItem(file) {
  const item = document.createElement("a");
  const name = document.createElement("div");
  name.className = "name pane-item-title";
  const meta = document.createElement("div");
  meta.className = "meta pane-item-meta";
  const hostSpan = document.createElement("span");
  hostSpan.className = "host identifier";
  const originSpan = document.createElement("span");
  originSpan.className = "file-origin";
  const ctimeSpan = document.createElement("span");
  ctimeSpan.className = "ctime identifier";
  meta.append(hostSpan, originSpan, ctimeSpan);
  item.appendChild(name);
  item.appendChild(meta);
  item.addEventListener("click", event => {
    if (!isPlainPrimaryClick(event) || item.target) return;
    event.preventDefault();
    history.pushState({atkPlan: true}, "", openedPageUrl(item.href));
    void planPreview.openFile(file.host, file.path, fileSource(file));
  });
  return item;
}

function updateFileItem(item, file, duplicate) {
  item.className = "file pane-item";
  item.toggleAttribute("data-duplicate", duplicate);
  if (isSelectedFile(file)) item.setAttribute("aria-current", "true");
  else item.removeAttribute("aria-current");
  item.href = filePageUrl(file.host, file.path, fileSource(file));
  const filename = displayFilename(file);
  item.querySelector(".name").textContent = filename;
  const sourceLabels = {
    "private-notes-plans": "従来の保存先", "claude-plans": "従来の作業先",
    "private-notes-wi-processing-lists": "保存先", "claude-wi-processing-lists": "作業先",
  };
  const origin = duplicate ? sourceLabels[fileSource(file)] || ROOT_DIRS[file.host]?.[fileSource(file)]?.portable_root : "";
  item.setAttribute("aria-label", [filename, file.host, origin, file.ctime].filter(Boolean).join("、"));
  item.title = file.path;
  item.querySelector(".host").textContent = file.host;
  const originSpan = item.querySelector(".file-origin");
  originSpan.hidden = !origin;
  originSpan.textContent = origin || "";
  const ctimeSpan = item.querySelector(".ctime");
  if (ctimeSpan) ctimeSpan.textContent = file.ctime;
}

function displayFilename(file) {
  return file.path.split(/[\\/]/u).at(-1) || file.path;
}

function renderFiles() {
  const q = document.getElementById("plans-filter").value.toLowerCase();
  const root = document.getElementById("files");
  const sentinel = document.getElementById("files-sentinel");
  visibleFiles = [];
  for (const file of files) {
    const haystack = (file.host + " " + file.path).toLowerCase();
    const matchesText = serverSearchKeys !== null && serverSearchKeys.has(fileKey(file));
    if (!haystack.includes(q) && !matchesText) continue;
    visibleFiles.push(file);
  }
  const seen = new Set();
  const duplicated = new Set();
  for (const file of visibleFiles) {
    const key = displayFilename(file);
    if (seen.has(key)) duplicated.add(key);
    seen.add(key);
  }
  const renderCount = Math.min(visibleLimit, visibleFiles.length);
  renderList(root, visibleFiles.slice(0, renderCount), fileKey, (file, existing) => {
    const item = existing || createFileItem(file);
    updateFileItem(item, file, duplicated.has(displayFilename(file)));
    return item;
  });
  if (sentinel) {
    sentinel.hidden = renderCount >= visibleFiles.length;
  }
  planPreview.updatePlanIdentity();
  renderRootWarnings();
  const empty = document.getElementById("plans-empty");
  empty.hidden = !listLoaded || visibleFiles.length > 0 || !searchComplete;
  empty.querySelector("p").textContent = files.length === 0
    ? "レビューの記録はまだありません。"
    : "一致するレビューの記録はありません。";
  empty.querySelector("button").hidden = !document.getElementById("plans-filter").value;
}

function renderRootWarnings() {
  const messages = [];
  for (const host of Object.keys(rootStatus)) {
    for (const source of Object.keys(rootStatus[host] || {})) {
      const status = rootStatus[host][source];
      if (status && status.status === "warning" && status.message) {
        messages.push(diagnostic("レビューの記録", host, planPreview.planTarget(host, source, null), "保存元を利用できません: " + status.message));
      }
    }
  }
  renderWarnings(document.getElementById("root-warnings"), messages);
}

function setupSentinelObserver() {
  const sentinel = document.getElementById("files-sentinel");
  if (!sentinel || sentinelObserver) return;
  const aside = document.querySelector("#screen-plans aside");
  sentinelObserver = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      if (visibleLimit >= visibleFiles.length) continue;
      visibleLimit += VISIBLE_FILES_STEP;
      renderFiles();
    }
  }, { root: aside || null, rootMargin: "400px 0px" });
  sentinelObserver.observe(sentinel);
}

const filesRead = createCurrentRead({
  screen: "plans", key: "list", message: "レビューの記録を取得できません。", target: "files", kept: true,
  keptLoading: () => [document.getElementById("plans-filter").parentElement, "レビューの記録を読み込み中"],
  read: async (_target, {signal, options, kept}) => {
    if (kept) return (await timedFetch("plans", BASE_PATH + "/api/review-records/files", {kept})).json();
    await subscribed;
    try {
      const response = await timedFetch("plans", BASE_PATH + "/api/review-records/files", {fresh: true, signal}, options.timing);
      if (!response.ok) throw responseFailure(response);
      return await response.json();
    } finally {
      document.getElementById("plans-list-loading").hidden = true;
    }
  },
  show: (next, {kept}) => {
    contentShown("plans", {kept});
    document.getElementById("plans-list-loading").hidden = true;
    files = next;
    listLoaded = true;
    renderFiles();
  },
});

function refreshFiles(timing) {
  return filesRead.refresh({timing});
}

let searchController;

function scheduleFullTextSearch() {
  searchController?.abort();
  const query = document.getElementById("plans-filter").value.trim();
  setUpdateError("plans", "search");
  if (searchTimer !== null) clearTimeout(searchTimer);
  const status = document.getElementById("search-status");
  const loading = document.getElementById("plans-search-loading");
  loading.hidden = true;
  status.textContent = "";
  searchComplete = !query;
  serverSearchKeys = query ? (query === lastSearchQuery ? lastSearchKeys : new Set()) : null;
  visibleLimit = VISIBLE_FILES_INITIAL;
  renderFiles();
  if (!query) return;
  const controller = new AbortController();
  searchController = controller;
  const {signal} = controller;
  let targets = [];
  const problems = new Map();
  const matched = new Map(query === lastSearchQuery ? lastSearchEntries : undefined);
  const confirmed = new Set();
  const run = createReadRecovery(signal, async failures => {
    loading.hidden = false;
    try {
      const params = new URLSearchParams({q: query});
      for (const host of targets) params.append("host", host);
      let response;
      for (let attempt = 0; ; attempt++) {
        response = await timedFetch("plans", BASE_PATH + "/api/review-records/search?" + params, {signal, prompt: true});
        if (response.status !== 409 || attempt >= SEARCH_SUPERSEDED_RETRIES) break;
        await new Promise(resolve => setTimeout(resolve, SEARCH_SUPERSEDED_RETRY_MS));
        signal.throwIfAborted();
      }
      if (response.status === 409) return true;
      if (!response.ok) {
        if (readFailure(response.status) === "temporary") throw new Error();
        setUpdateError("plans", "search");
        status.textContent = "レビューの記録を検索できません。";
        return false;
      }
      const payload = await response.json();
      signal.throwIfAborted();
      const entries = Array.isArray(payload) ? payload : payload.entries;
      const nextProblems = Object.entries(payload.failures ?? {});
      for (const host of targets) problems.delete(host);
      for (const [host, status] of nextProblems) problems.set(host, status);
      for (const [key, entry] of matched) {
        // 共有の記録は、項目の端末が失敗しても、ほかの端末で一致している。 pyfltr: allow-comment(判断の理由)
        if (confirmed.has(key)) continue;
        if (problems.get(entry.host) !== 503 && (!targets.length || targets.includes(entry.host))) matched.delete(key);
      }
      for (const entry of entries) {
        matched.set(fileKey(entry), entry);
        confirmed.add(fileKey(entry));
      }
      targets = [...problems].filter(([, code]) => code === 503).map(([host]) => host);
      const denied = [...problems].filter(([, code]) => code !== 503);
      serverSearchKeys = new Set(matched.keys());
      searchComplete = problems.size === 0;
      if (searchComplete) {
        lastSearchQuery = query;
        lastSearchKeys = serverSearchKeys;
        lastSearchEntries = matched;
      }
      status.textContent = denied.length ? "検索できない対象があります。" : "";
      if (targets.length && failures) setUpdateError("plans", "search", "一部のレビューの記録を検索できません。", run, {hosts: targets});
      else if (!targets.length) setUpdateError("plans", "search");
      renderFiles();
      return targets.length > 0;
    } catch {
      if (signal.aborted) return false;
      status.textContent = "";
      setUpdateError("plans", "search", "レビューの記録を検索できません。", run);
      renderFiles();
      return true;
    } finally {
      if (!signal.aborted) loading.hidden = true;
    }
  });
  searchTimer = setTimeout(run, SEARCH_DEBOUNCE_MS);
}

function createStateRead(key, show, fallback) {
  return createCurrentRead({
    screen: "plans", key, message: "レビューの記録の取得元を更新できません。", target: key,
    read: async (_target, {signal}) => {
      const read = path => timedFetch("plans", BASE_PATH + "/api/review-records/" + path, {fresh: true, signal});
      let response = await read(key);
      if (response.status === 404 && fallback) response = await read(fallback);
      if (readFailure(response.status) === "temporary") throw responseFailure(response);
      return response.ok ? response.json() : null;
    },
    show: info => { if (info) show(info); },
  });
}

const hostStatusRead = createStateRead("host-status", info => {
  for (const host of Object.keys(hostStatus)) if (!(host in info)) updateHostState(host, null);
  for (const [host, status] of Object.entries(info)) updateHostState(host, status);
});

const rootInfoRead = createStateRead("root-info", info => {
  for (const host of Object.keys(ROOT_DIRS)) {
    if (!(host in info)) delete ROOT_DIRS[host];
  }
  Object.assign(ROOT_DIRS, info);
  if (planPreview.selection.host) planPreview.updateCopyPathButton(planPreview.selection.host, planPreview.selection.source);
  renderFiles();
}, "host-info");

const rootStatusRead = createStateRead("root-status", info => {
  rootStatus = info;
  renderRootWarnings();
});

async function resyncFromServer({trigger = "resync", event = null, receivedAt} = {}) {
  const operation = beginOperation("plans", "external-reload", {
    startedAt: receivedAt, trigger, ...(event ? {notify_delay_ms: notifyDelayMs(event)} : {}),
  });
  try {
    await refreshFiles(operation.timing);
    // 更新時刻は同じ時刻刻み内の連続した書き換えで変わらないため、本文の変化の判定には使わない。
    // 本文を毎回取り直し、変化の有無は`current_read.js`が表示済みの内容との比較で判定する。
    // pyfltr: allow-comment(判断の理由)
    await planPreview.updatePreview(operation.timing);
  } finally {
    operation.end();
  }
}

function applyRootInfoUpdate(payload) {
  rootInfoRead.outdate();
  if (payload.info === null) {
    delete ROOT_DIRS[payload.host];
  } else {
    ROOT_DIRS[payload.host] = payload.info;
  }
  if (planPreview.selection.host === payload.host) planPreview.updateCopyPathButton(planPreview.selection.host, planPreview.selection.source);
}

const SSE_MESSAGE_HANDLERS = {
  "host-status": (payload) => {
    hostStatusRead.outdate();
    updateHostState(payload.host, payload.status);
    renderFiles();
  },
  host_info_update: applyRootInfoUpdate,
  root_info_update: applyRootInfoUpdate,
  "root-status": (payload) => {
    rootStatusRead.outdate();
    rootStatus[payload.host] = payload.status || {};
    renderRootWarnings();
  },
};

const INITIAL_SUBSCRIBE_WAIT_MS = 300;
let initialLoadStarted = false;
let resolveFirstSubscription = () => {};
const firstSubscription = new Promise(resolve => { resolveFirstSubscription = resolve; });
let subscribed = Promise.resolve();

function subscribeEvents() {
  connectEvents("plans", {
    subscribed: () => {
      if (!initialLoadStarted) {
        resolveFirstSubscription();
        return;
      }
      void forceResync();
    },
    message: (event) => {
      const receivedAt = performance.now();
      void handleSseMessage(event, SSE_MESSAGE_HANDLERS, () => resyncFromServer({trigger: "sse", event, receivedAt}));
    },
  });
}

// 同じ接続先への同時接続は6本までで、更新通知も1本を使う。3件を同時に取得すると、ほかの読み取りに残る接続が減る。
// pyfltr: allow-comment(外部制約)
async function refreshSourceStates() {
  await hostStatusRead.refresh();
  await rootInfoRead.refresh();
  await rootStatusRead.refresh();
}

async function forceResync() {
  const listed = resyncFromServer();
  void refreshSourceStates();
  await listed;
}

function bindScreenEvents() {
  const search = document.getElementById("plans-filter");
  bindSearchScopeTooltip(search);
  search.addEventListener("input", () => {
    writeSearch(search);
    scheduleFullTextSearch();
  });
  planPreview.bindCopyButtons();
  document.getElementById("plans-menu-btn").addEventListener("click", () => showPlanList({focus: true}));
  document.getElementById("plans-clear-filter").addEventListener("click", () => {
    search.value = "";
    writeSearch(search);
    scheduleFullTextSearch();
    search.focus();
  });
  document.getElementById("preview").addEventListener("click", (event) => {
    const link = event.target.closest("a[data-plan-path]");
    if (!link || !isPlainPrimaryClick(event) || link.target) return;
    event.preventDefault();
    history.pushState({atkPlan: true}, "", openedPageUrl(link.href));
    void planPreview.openFile(planPreview.selection.host, link.dataset.planPath, planPreview.selection.source);
  });
}

async function restoreFileFromUrl() {
  if (!isPlanPagePath(location.pathname)) return;
  if (restoreSearch(document.getElementById("plans-filter"))) scheduleFullTextSearch();
  const selection = fileSelectionFromUrl();
  if (!selection) {
    showPlanList({focus: isMobileViewport()});
    return;
  }
  const current = planPreview.selection;
  const showingDetail = document.getElementById("plans-app").dataset.view === "detail";
  if (showingDetail && current.host === selection.host && current.path === selection.path && current.source === selection.source) return;
  await planPreview.openFile(selection.host, selection.path, selection.source);
}

async function init() {
  const bootstrap = JSON.parse(document.getElementById("plans-bootstrap").textContent);
  ROOT_DIRS = bootstrap.root_dirs;
  bindScreenEvents();
  const preview = document.getElementById("preview");
  const main = preview.closest("main");
  attachScrollEdges(main, main.querySelector(".plan-actions"), preview, {icons: true});
  // Chromium系のバックグラウンドタブはタイマー・SSEコールバックを抑制するため、通知のみに依存するとタブ復帰時に溜まった
  // イベントの処理が数秒遅れる。 pyfltr: allow-comment(外部制約)
  resyncWhenVisible(forceResync);
  globalThis.addEventListener?.("popstate", () => { void restoreFileFromUrl(); });

  const selection = fileSelectionFromUrl();
  if (isPlanPagePath(location.pathname) && restoreSearch(document.getElementById("plans-filter"))) scheduleFullTextSearch();
  subscribeEvents();
  subscribed = Promise.race([firstSubscription, new Promise(resolve => setTimeout(resolve, INITIAL_SUBSCRIBE_WAIT_MS))])
    .then(() => { initialLoadStarted = true; });
  const listed = refreshFiles();
  await subscribed;
  const matches = files.filter(file => file.host === selection?.host && file.path === selection?.path);
  let explicitPreview;
  if (selection && !planPreview.used) {
    document.getElementById("plans-app").dataset.view = "detail";
    if (selection.source || matches.length === 1) {
      explicitPreview = planPreview.openFile(selection.host, selection.path, selection.source, false);
    } else {
      preview.replaceChildren();
      planPreview.showLoading();
    }
  }
  void refreshSourceStates();
  await listed;
  setupSentinelObserver();
  if (explicitPreview || planPreview.used) {
    await explicitPreview;
    return;
  }
  if (selection) {
    await planPreview.openFile(selection.host, selection.path, selection.source, false);
  } else if (files.length > 0 && !isMobileViewport()) {
    await planPreview.openFile(files[0].host, files[0].path, fileSource(files[0]));
  }
}

registerScreen("plans", {init});
