import {readFailure} from "./common.js";
import {
  BASE_PATH, SERVE_HOST, diagnostic, connectEvents, handleSseMessage, isSelected, navigateRelative, renderList, renderWarnings,
  resyncWhenVisible, updateNavButtons, timedFetch, beginOperation, notifyDelayMs, attachScrollEdges, recordUpdateSuccess, setUpdateError, createReadRecovery, setDisplayedReadError
} from "./common.js";
import {createPlanPreview, planPreviewScroller} from "./plans_preview.js";
import {registerScreen} from "./shell.js";

// ページロード時の初期値は単一HTMLのJSONブロックへ埋め込み、初回の`init`で読み取る。
// ホスト名 -> 保存元ID -> {portable_root, home, os_type, os_name}。旧単一root形式の
// {root, home, os_type, os_name}も受理し、保存元IDは画面へ表示しない。
let ROOT_DIRS = {};
// `host_info_update`受信のたびに加算するカウンタ。`refreshHostInfo`がfetch中に発生した
// SSE更新を検出し、古いスナップショットで新しい状態を上書きしないようにするために使う。
let hostInfoEventCounter = 0;

let files = [];
let listLoaded = false;
// ホスト別の接続状態。connected / connecting / disconnected。
const hostStatus = {};
// ホスト・保存元別のroot警告。source IDは表示せず、エンドユーザーが復旧判断できる本文だけを表示する。
let rootStatus = {};
// renderFilesが最後に描画したエントリ列（フィルタ適用後の全件）。
// ↑↓ナビゲーションは選択中項目の前後インデックスをこの列から算出する。
// DOM化対象は先頭から`visibleLimit`件のみで、残りは末尾の番兵をIntersectionObserverで検出して段階的に描画する。
let visibleFiles = [];
let searchTimer = null;
let searchComplete = true;
let serverSearchKeys = null;
let lastSearchQuery = "";
let lastSearchKeys;
let lastSearchEntries;
const SEARCH_DEBOUNCE_MS = 300;
// SSHフォールバック検索の直列化は全クライアント横断で働くため、別クライアント・別タブの検索で
// 自身の要求が打ち切られて409になることがある。自身にとっては最新世代の要求なので、
// 失敗表示にせず間隔を空けて再試行する。
const SEARCH_SUPERSEDED_RETRIES = 3;
const SEARCH_SUPERSEDED_RETRY_MS = 200;

// 一覧描画件数の初期上限と拡張ステップ。
// `~/.claude/plans/`が数百件規模に達するとフィルタ入力・スクロール・差分更新の件数に比例した処理時間が目立つため、
// 初期はフィルタ後の先頭100件のみDOM化し、末尾の番兵が可視範囲に入るたびに100件ずつ拡張する。
const VISIBLE_FILES_INITIAL = 100;
const VISIBLE_FILES_STEP = 100;
let visibleLimit = VISIBLE_FILES_INITIAL;
let sentinelObserver = null;

const hostFailures = new Map();

const planPreview = createPlanPreview({
  filePageUrl, fileQuery, fileSelectionFromUrl, fileSource, getFiles: () => files, getRootDirs: () => ROOT_DIRS,
  isMobileViewport, refreshFiles, renderFiles, showPlanList,
});

function updateHostState(host, status) {
  if (status === "disconnected" && hostStatus[host] !== status) {
    const failures = (hostFailures.get(host) ?? 0) + 1;
    hostFailures.set(host, failures);
    if (failures >= 2) {
      setUpdateError("plans", `host:${host}`, `${host}の処理対象WI一覧を取得できません。`, () => {
        void timedFetch("plans", BASE_PATH + "/api/plans/retry-host?" + new URLSearchParams({host}), {
          method: "POST", signal: AbortSignal.timeout(10_000),
        }).catch(() => {});
      });
    }
  } else if (status === "connected") {
    hostFailures.delete(host);
    recordUpdateSuccess("plans", `host:${host}`);
  }
  hostStatus[host] = status;
}

function fileSource(file) { return file.source_id || file.source || ""; }

function fileKey(file) {
  const source = fileSource(file);
  return source ? file.host + "\\u0000" + source + "\\u0000" + file.path : file.host + "\\u0000" + file.path;
}

function fileQuery(host, path, source) {
  const sourceQuery = source ? "&source=" + encodeURIComponent(source) : "";
  return "host=" + encodeURIComponent(host) + "&path=" + encodeURIComponent(path) + sourceQuery;
}

function filePageUrl(host, path, source) {
  return `${BASE_PATH}/wi-processing-lists?${fileQuery(host, path, source)}`;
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

function isPlainPrimaryClick(event) {
  return event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
}

function isSelectedFile(file) {
  return isSelected(planPreview.selection, {host: file.host, source: fileSource(file), path: file.path});
}

function isMobileViewport() {
  return window.matchMedia("(max-width: 768px)").matches;
}

function showPlanList({focus = false} = {}) {
  document.getElementById("plans-app").dataset.view = "list";
  if (focus) {
    const sidebar = document.getElementById("plans-sidebar");
    (sidebar.querySelector('[aria-current="true"]') ?? document.getElementById("plans-filter")).focus();
  }
}

// 段階展開前の項目へ移る時は、一覧にも選択した行が現れるまで表示範囲を広げる。 pyfltr: allow-comment
function openRelativeFile(target, position) {
  if (position >= visibleLimit) {
    visibleLimit = Math.ceil((position + 1) / VISIBLE_FILES_STEP) * VISIBLE_FILES_STEP;
    renderFiles();
  }
  history.pushState({atkPlan: true}, "", filePageUrl(target.host, target.path, fileSource(target)));
  void planPreview.openFile(target.host, target.path, fileSource(target));
}

function createFileItem(file) {
  // 1ファイルエントリのDOMノードを生成する。差分更新で項目を追加する際に呼ぶ。
  const item = document.createElement("a");
  const name = document.createElement("div");
  name.className = "name pane-item-title";
  const prefix = document.createElement("span");
  prefix.className = "file-name-prefix";
  name.append(prefix, document.createElement("span"));
  const meta = document.createElement("div");
  meta.className = "meta pane-item-meta";
  const hostSpan = document.createElement("span");
  hostSpan.className = "host";
  const ctimeSpan = document.createElement("span");
  ctimeSpan.className = "ctime";
  meta.appendChild(hostSpan);
  meta.appendChild(ctimeSpan);
  item.appendChild(name);
  item.appendChild(meta);
  item.addEventListener("click", event => {
    if (!isPlainPrimaryClick(event) || item.target) return;
    event.preventDefault();
    history.pushState({atkPlan: true}, "", item.href);
    void planPreview.openFile(file.host, file.path, fileSource(file));
  });
  return item;
}

function updateFileItem(item, file, duplicate) {
  // 既存ノードのテキスト・クラス・バッジを最新値で上書きする。
  item.className = "file pane-item";
  if (isSelectedFile(file)) item.setAttribute("aria-current", "true");
  else item.removeAttribute("aria-current");
  item.href = filePageUrl(file.host, file.path, fileSource(file));
  const name = item.querySelector(".name");
  const filename = file.path.split(/[\\/]/u).at(-1) || file.path;
  const letters = Array.from(filename);
  const suffixLength = 14;
  name.firstElementChild.textContent = letters.slice(0, -suffixLength).join("");
  name.lastElementChild.textContent = letters.slice(-suffixLength).join("");
  const sourceLabels = {
    "private-notes-plans": "旧保存先", "claude-plans": "旧作業先",
    "private-notes-wi-processing-lists": "保存先", "claude-wi-processing-lists": "作業先",
  };
  const origin = duplicate ? sourceLabels[fileSource(file)] || ROOT_DIRS[file.host]?.[fileSource(file)]?.portable_root : "";
  const host = [file.host, origin].filter(Boolean).join(" · ");
  item.setAttribute("aria-label", [filename, host, file.ctime].filter(Boolean).join("、"));
  item.title = file.path;
  item.querySelector(".host").textContent = host;
  const ctimeSpan = item.querySelector(".ctime");
  if (ctimeSpan) ctimeSpan.textContent = file.ctime;
}

function renderFiles() {
  // ファイル一覧を差分更新する。既存ノードを再利用することで、
  // ファイル数が多い環境でのフィルタ入力遅延・スクロール位置のジャンプを抑える。
  // DOM化対象はフィルタ後の先頭`visibleLimit`件のみ。未描画分は末尾の番兵を`IntersectionObserver`で
  // 検出して段階拡張する（数百件規模の差分更新コストを抑えるため）。
  const q = document.getElementById("plans-filter").value.toLowerCase();
  const root = document.getElementById("files");
  const sentinel = document.getElementById("files-sentinel");
  visibleFiles = [];
  for (const file of files) {
    // ホスト名・パスのクライアント一致と、サーバーによる本文一致の和集合を表示する。
    const haystack = (file.host + " " + file.path).toLowerCase();
    const matchesText = serverSearchKeys !== null && serverSearchKeys.has(fileKey(file));
    if (!haystack.includes(q) && !matchesText) continue;
    visibleFiles.push(file);
  }
  const seen = new Set();
  const duplicated = new Set();
  const identity = file => JSON.stringify([file.host, file.path]);
  for (const file of visibleFiles) {
    const key = identity(file);
    if (seen.has(key)) duplicated.add(key);
    seen.add(key);
  }
  const renderCount = Math.min(visibleLimit, visibleFiles.length);
  renderList(root, visibleFiles.slice(0, renderCount), fileKey, (file, existing) => {
    const item = existing || createFileItem(file);
    updateFileItem(item, file, duplicated.has(identity(file)));
    return item;
  });
  // 番兵は未描画分が残る場合だけ表示する。`hidden`属性を付ければ`display: none`になり、
  // IntersectionObserverの`isIntersecting`通知も止まる。
  if (sentinel) {
    sentinel.hidden = renderCount >= visibleFiles.length;
  }
  updateNavButtons(
    document.getElementById("prev-btn"), document.getElementById("next-btn"), visibleFiles, isSelectedFile
  );
  planPreview.updatePlanIdentity();
  renderRootWarnings();
  const empty = document.getElementById("plans-empty");
  empty.hidden = !listLoaded || visibleFiles.length > 0 || !searchComplete;
  empty.querySelector("p").textContent = files.length === 0
    ? "処理対象WI一覧はまだありません。"
    : "一致する処理対象WI一覧はありません。";
  empty.querySelector("button").hidden = !document.getElementById("plans-filter").value;
}

function renderRootWarnings() {
  const messages = [];
  for (const host of Object.keys(rootStatus)) {
    for (const source of Object.keys(rootStatus[host] || {})) {
      const status = rootStatus[host][source];
      if (status && status.status === "warning" && status.message) {
        messages.push(diagnostic("計画", host, planPreview.planTarget(host, source, null), "計画rootを利用できません: " + status.message));
      }
    }
  }
  renderWarnings(document.getElementById("root-warnings"), messages);
}

function setupSentinelObserver() {
  // `root`をaside（一覧をスクロールするコンテナー）に指定して、
  // スクロールコンテナー内での可視性を判定する。
  // `rootMargin`で末尾到達前に先読みし、スクロール停止前に拡張が完了するようにする。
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

async function refreshFiles(timing = {}) {
  try {
    const res = await timedFetch("plans", BASE_PATH + "/api/plans/files", {}, timing);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    files = await res.json();
    listLoaded = true;
    recordUpdateSuccess("plans", "list");
    renderFiles();
  } catch (error) {
    if (error.name !== "AbortError") setDisplayedReadError("plans", "list", "処理対象WI一覧を取得できません。", refreshFiles);
  } finally {
    document.getElementById("plans-list-loading").hidden = true;
  }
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
  const run = createReadRecovery(signal, async failures => {
    loading.hidden = false;
    try {
      const params = new URLSearchParams({q: query});
      for (const host of targets) params.append("host", host);
      let response;
      for (let attempt = 0; ; attempt++) {
        response = await timedFetch("plans", BASE_PATH + "/api/plans/search?" + params, {signal});
        if (response.status !== 409 || attempt >= SEARCH_SUPERSEDED_RETRIES) break;
        await new Promise(resolve => setTimeout(resolve, SEARCH_SUPERSEDED_RETRY_MS));
        signal.throwIfAborted();
      }
      if (response.status === 409) return true;
      if (!response.ok) {
        if (readFailure(response.status) === "temporary") throw new Error();
        setUpdateError("plans", "search");
        status.textContent = "処理対象WI一覧を検索できません。";
        return false;
      }
      const payload = await response.json();
      signal.throwIfAborted();
      const entries = Array.isArray(payload) ? payload : payload.entries;
      const nextProblems = Object.entries(payload.failures ?? {});
      for (const host of targets) problems.delete(host);
      for (const [host, status] of nextProblems) problems.set(host, status);
      for (const [key, entry] of matched) {
        if (problems.get(entry.host) !== 503 && (!targets.length || targets.includes(entry.host))) matched.delete(key);
      }
      for (const entry of entries) matched.set(fileKey(entry), entry);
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
      if (targets.length && failures) setUpdateError("plans", "search", "一部の処理対象WI一覧を検索できません。", run);
      else if (!targets.length) setUpdateError("plans", "search");
      renderFiles();
      return targets.length > 0;
    } catch {
      if (signal.aborted) return false;
      status.textContent = "";
      setUpdateError("plans", "search", "処理対象WI一覧を検索できません。", run);
      renderFiles();
      return true;
    } finally {
      if (!signal.aborted) loading.hidden = true;
    }
  });
  searchTimer = setTimeout(run, SEARCH_DEBOUNCE_MS);
}

async function readPlanState(key, retry, fallback) {
  try {
    let response = await timedFetch("plans", BASE_PATH + "/api/plans/" + key);
    if (response.status === 404 && fallback) response = await timedFetch("plans", BASE_PATH + "/api/plans/" + fallback);
    if (readFailure(response.status) === "temporary") throw new Error();
    setUpdateError("plans", key);
    return response.ok ? await response.json() : null;
  } catch {
    setDisplayedReadError("plans", key, "処理対象WI一覧の取得元を更新できません。", retry);
    return null;
  }
}

async function refreshHostStatus() {
  const info = await readPlanState("host-status", refreshHostStatus);
  for (const [host, status] of Object.entries(info ?? {})) updateHostState(host, status);
}

// fetch中に届いたSSE更新を検出したときに適用を1回見送るだけだと、その更新が別ホストのものでも
// スナップショット全体を捨てることになり、取りこぼしの補正が1回で終わらない場合に表示が最新になるまで
// 遅れる。カウンタが安定するまで最大でこの回数だけfetchを繰り返す。
const HOST_INFO_REFRESH_MAX_ATTEMPTS = 3;

async function refreshHostInfo() {
  // SSE取りこぼし対策。接続時／再接続時に必ず一度ずつ呼ぶ。
  // fetch開始前後でhostInfoEventCounterを比較し、変化していればそのフェッチによるスナップショットは
  // 新しいSSE更新より古い可能性があるため、カウンタが安定するまで取得し直す。上限到達時は
  // 適用を見送る。ROOT_DIRSはSSE側の処理で既に正しく更新済みであり、次回呼び出し時に整合を取る。
  for (let attempt = 0; attempt < HOST_INFO_REFRESH_MAX_ATTEMPTS; attempt++) {
    const counterBefore = hostInfoEventCounter;
    const info = await readPlanState("root-info", refreshHostInfo, "host-info");
    if (!info) return;
    if (hostInfoEventCounter !== counterBefore) continue;
    for (const host of Object.keys(ROOT_DIRS)) {
      if (!(host in info)) delete ROOT_DIRS[host];
    }
    Object.assign(ROOT_DIRS, info);
    if (planPreview.selection.host) planPreview.updateCopyPathButton(planPreview.selection.host, planPreview.selection.source);
    return;
  }
}

async function refreshRootStatus() {
  const info = await readPlanState("root-status", refreshRootStatus);
  if (info) {
    rootStatus = info;
    renderRootWarnings();
  }
}

// 所要は契機（変更通知・再接続・表示復帰）の受信から、一覧とプレビューの再描画までを1件の操作として残す。
async function resyncFromServer({trigger = "resync", event = null, receivedAt} = {}) {
  const operation = beginOperation("plans", "external-reload", {
    startedAt: receivedAt, trigger, ...(event ? {notify_delay_ms: notifyDelayMs(event)} : {}),
  });
  try {
    await refreshFiles(operation.timing);
    if (!planPreview.selection.path || !planPreview.selection.host) return;
    // 更新時刻は同じ時刻刻み内の連続した書き換えで変わらないため、本文の変化の判定には使わない。
    // 本文を毎回取り直し、変化の有無は`updatePreview`が適用済みHTMLとの比較で判定する。
    if (files.some(isSelectedFile)) await (planPreview.updatePreview(operation.timing));
  } finally {
    operation.end();
  }
}

function applyRootInfoUpdate(payload) {
  hostInfoEventCounter++;
  if (payload.info === null) {
    delete ROOT_DIRS[payload.host];
  } else {
    ROOT_DIRS[payload.host] = payload.info;
  }
  if (planPreview.selection.host === payload.host) planPreview.updateCopyPathButton(planPreview.selection.host, planPreview.selection.source);
}

// 名前の無い通知の種類ごとの処理。旧形式（dataが"refresh"文字列固定）と、処理を持たない種類と
// JSONとして解析できない本文は、取りこぼしを避けるため再同期する。
const SSE_MESSAGE_HANDLERS = {
  "host-status": (payload) => {
    updateHostState(payload.host, payload.status);
    renderFiles();
  },
  host_info_update: applyRootInfoUpdate,
  root_info_update: applyRootInfoUpdate,
  "root-status": (payload) => {
    rootStatus[payload.host] = payload.status || {};
    renderRootWarnings();
  },
};

// 初期取得はサーバーが購読を登録した合図（`subscribed`）の後に始める。登録後の変更は通知で届くため、
// 最初の接続では一覧を取り直さない。合図が届かない場合も初期表示を遅らせすぎないよう、待つのは短い上限までとする。
const INITIAL_SUBSCRIBE_WAIT_MS = 300;
let initialLoadStarted = false;
let resolveFirstSubscription = () => {};
const firstSubscription = new Promise(resolve => { resolveFirstSubscription = resolve; });

function subscribeEvents() {
  // 接続断後の自動再接続と無通信時の再接続の間に発生したSSEイベントは取り逃される。
  // 初期取得を始めた後の購読の登録（自動再接続・無通信後の再接続を含む）では、ホスト状態とファイル一覧を強制再同期する。
  connectEvents("/api/plans/events", {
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

// 強制再同期の本体。ホスト別接続状態とファイル一覧を順に取り直し、即時に追従させる。
async function forceResync() {
  await (refreshHostStatus());
  await (refreshHostInfo());
  await (refreshRootStatus());
  await (resyncFromServer());
}

function bindSearchScopeTooltip(search) {
  const field = search.closest(".plans-search-field");
  const tooltip = field.querySelector('[role="tooltip"]');
  const allowTooltip = () => field.removeAttribute("data-dismissed");
  field.addEventListener("pointerenter", allowTooltip);
  search.addEventListener("focus", allowTooltip);
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || !tooltip.getClientRects().length) return;
    field.setAttribute("data-dismissed", "");
    if (event.target === search) event.preventDefault();
  });
}

function bindScreenEvents() {
  const search = document.getElementById("plans-filter");
  bindSearchScopeTooltip(search);
  search.addEventListener("input", () => {
    // フィルタ条件が変わったら表示上限を初期値へ戻し、先頭から100件のみ再描画する。
    // 段階展開で伸びた上限を保ったままにすると、フィルタ後の結果が少なくても無駄な走査が残るため。
    scheduleFullTextSearch();
  });
  document.getElementById("copy-btn").addEventListener("click", planPreview.copySelectedRaw);
  document.getElementById("copy-path-btn").addEventListener("click", planPreview.copySelectedPath);
  document.getElementById("prev-btn").addEventListener("click", () => {
    navigateRelative(visibleFiles, isSelectedFile, -1, openRelativeFile);
  });
  document.getElementById("next-btn").addEventListener("click", () => {
    navigateRelative(visibleFiles, isSelectedFile, 1, openRelativeFile);
  });
  document.getElementById("plans-menu-btn").addEventListener("click", () => showPlanList({focus: true}));
  document.getElementById("plans-clear-filter").addEventListener("click", () => {
    document.getElementById("plans-filter").value = "";
    scheduleFullTextSearch();
    document.getElementById("plans-filter").focus();
  });
  document.getElementById("preview").addEventListener("click", (event) => {
    // 付属計画は計画一覧に載らないため、サーバーが本文へ付与したリンクだけから選択できる。
    // 本文は表示のたびに差し替わるので、親要素への委譲で受け取る。
    const link = event.target.closest("a[data-plan-path]");
    if (!link || !isPlainPrimaryClick(event) || link.target) return;
    event.preventDefault();
    history.pushState({atkPlan: true}, "", link.href);
    void planPreview.openFile(planPreview.selection.host, link.dataset.planPath, planPreview.selection.source);
  });
}

async function restoreFileFromUrl() {
  if (!isPlanPagePath(location.pathname)) return;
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
  const initialPreviewGeneration = planPreview.generation;
  const bootstrap = JSON.parse(document.getElementById("plans-bootstrap").textContent);
  ROOT_DIRS = bootstrap.root_dirs;
  bindScreenEvents();
  const preview = document.getElementById("preview");
  const main = preview.closest("main");
  attachScrollEdges(main, main.querySelector(".detail-toolbar"), preview, {
    icons: true, scrollTarget: planPreviewScroller,
  });
  // バックグラウンドthrottling対策。Chromium系のバックグラウンドタブはタイマー・SSEコールバックを
  // 抑制するため、通知のみに依存するとタブ復帰時に溜まったイベントの処理が数秒遅れる。
  resyncWhenVisible(forceResync);
  globalThis.addEventListener?.("popstate", () => { void restoreFileFromUrl(); });

  const selection = fileSelectionFromUrl();
  subscribeEvents();
  await Promise.race([firstSubscription, new Promise(resolve => setTimeout(resolve, INITIAL_SUBSCRIBE_WAIT_MS))]);
  initialLoadStarted = true;
  let explicitPreview;
  if (selection && planPreview.generation === initialPreviewGeneration) {
    document.getElementById("plans-app").dataset.view = "detail";
    if (selection.source) {
      explicitPreview = planPreview.openFile(selection.host, selection.path, selection.source, false);
    } else {
      // 保存元を省いた直リンクは、同じパスが複数の保存元にあると本文を取得できない。 pyfltr: allow-comment
      preview.replaceChildren();
      planPreview.beginPreviewLoading(initialPreviewGeneration);
    }
  }
  await (refreshHostStatus());
  await (refreshHostInfo());
  await (refreshRootStatus());
  await (refreshFiles());
  setupSentinelObserver();
  // 初期取得より先に始まった閲覧を、自動選択で開き直さない。
  if (explicitPreview || planPreview.generation !== initialPreviewGeneration) {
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
