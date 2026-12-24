import {orderedRepositories} from "./common.js";
import {createCurrentRead} from "./current_read.js";
import {showPageNotifications} from "./wi_push.js";
import {
  ENTRY_PAGE_SIZE, PROCESSABLE_STATES, byId, entryKey, repositoryName, wiState
} from "./wi_state.js";
import {
  reloadFromExternalChange
} from "./wi.js";
import {
  buildQuery, refreshRepositoryDisplays, renderEntries, setDisplayMode
} from "./wi_list_render.js";
import {
  api, resolveFailure, setGlobalError
} from "./wi_feedback.js";
import {
  renderWaitingNavigation
} from "./wi_waiting.js";
import {
  updateCreateBranchChoices
} from "./wi_create.js";

function captureListLoadingView() {
  return {
    indicator: byId('loading-indicator'),
    list: byId('entry-list'),
    previous: byId('previous-page-button'),
    next: byId('next-page-button'),
    status: byId('pagination-status')
  };
}

export function renderListLoading(view = captureListLoadingView()) {
  view.indicator.hidden = !(wiState.listLoadingVisible || wiState.userListOperation || wiState.detailRequestPending);
  view.list.setAttribute('aria-busy', String(Boolean(wiState.listRequestPending || wiState.userListOperation)));
  renderPagination(view);
}

export function beginUserListOperation() {
  // 一覧条件を変える操作が始まった時点で、それより前に始めた一覧取得の応答を無効にする。
  // 検索欄のデバウンス中も旧取得の一覧反映を防ぐため。
  wiState.userListOperation = {};
  listRead.leave();
  return wiState.userListOperation;
}

export function endUserListOperation(operation) {
  if (!isCurrentUserListOperation(operation)) return;
  wiState.userListOperation = null;
  renderListLoading();
  if (wiState.externalListReloadPending) {
    wiState.externalListReloadPending = false;
    void reloadFromExternalChange();
  } else if (listRead.target === undefined) {
    // 操作の始めに中断した取得と再試行を、操作が一覧を読まずに終わった時（移動の失敗など）に引き継ぐ。 pyfltr: allow-comment
    void loadEntries({showLoading: false});
  }
}

// 操作が自分で読んだ一覧を表示した時に、その後の読み直しの対象にする。 pyfltr: allow-comment
export function adoptDisplayedList() {
  listRead.adopt(buildQuery(wiState.currentPage).toString());
}

export function isCurrentUserListOperation(operation) {
  return operation === wiState.userListOperation;
}

export function cancelSearchTimer() {
  if (wiState.searchTimer !== null) clearTimeout(wiState.searchTimer);
  wiState.searchTimer = null;
}

export function renderPagination(view = captureListLoadingView()) {
  const {previous, next, status} = view;
  if (!previous || !next || !status) return;
  const page = wiState.pagination.page || wiState.currentPage;
  const pageCount = wiState.pagination.page_count || 1;
  status.textContent = `ページ ${page} / ${pageCount}（全${wiState.pagination.total_count}件）`;
  const busy = Boolean(wiState.listRequestPending || wiState.userListOperation);
  for (const [button, unavailable] of [[previous, busy || page <= 1], [next, busy || page >= pageCount]]) {
    button.disabled = false;
    if (unavailable) button.setAttribute('aria-disabled', 'true');
    else button.removeAttribute('aria-disabled');
  }
  previous.setAttribute('aria-label', `前のページ（現在${page}ページ）`);
  next.setAttribute('aria-label', `次のページ（現在${page}ページ）`);
}

export async function movePage(offset) {
  if (wiState.listRequestPending || wiState.userListOperation) return;
  const targetPage = Math.min(
    Math.max(1, wiState.currentPage + offset),
    wiState.pagination.page_count || 1
  );
  if (targetPage === wiState.currentPage) return;
  wiState.currentPage = targetPage;
  await (loadEntries({announce: true}));
}

export function applyPagination(payload) {
  const metadata = payload.pagination;
  if (metadata && Number.isInteger(metadata.page) && metadata.page > 0 &&
      Number.isInteger(metadata.page_count) && metadata.page_count > 0 &&
      Number.isInteger(metadata.total_count) && metadata.total_count >= 0) {
    wiState.pagination = {
      page: metadata.page,
      page_size: Number.isInteger(metadata.page_size) && metadata.page_size > 0
        ? metadata.page_size : ENTRY_PAGE_SIZE,
      page_count: metadata.page_count,
      total_count: metadata.total_count
    };
    wiState.currentPage = metadata.page;
    return;
  }
  const totalCount = Array.isArray(payload.entries) ? payload.entries.length : 0;
  wiState.pagination = {
    page: wiState.currentPage,
    page_size: ENTRY_PAGE_SIZE,
    page_count: Math.max(1, Math.ceil(totalCount / ENTRY_PAGE_SIZE)),
    total_count: totalCount
  };
}

let countScope;

const listRead = createCurrentRead({
  screen: 'wi', key: 'list', message: 'WI一覧を取得できません。',
  read: async (query, {signal, options}) => {
    const lists = wiState.keptLists;
    return {lists, payload: await api(`/api/entries?${query}`, {signal, timing: options.timing})};
  },
  show: ({lists, payload}) => {
    resolveFailure('list');
    showList(payload);
    keepList(lists, listRead.target, payload);
  },
  refuse: error => {
    wiState.pendingListAnnouncement = false;
    setGlobalError(error.message, 'list');
  },
  beforeNotice: (_error, {options}) => {
    // 失敗の後に表示できた一覧は、件数を伝える。 pyfltr: allow-comment
    wiState.pendingListAnnouncement = true;
    return keepClearButtonVisible(options.visibleClearOrigin);
  },
  onBusy: ({reading, options, queued}) => {
    wiState.listRequestPending = reading;
    wiState.listLoadingVisible = reading && Boolean(wiState.listLoadingVisible || options?.showLoading || queued?.showLoading);
    renderListLoading();
  }
});

function listViewportShift(control, scrollArea, margin = 0) {
  const bounds = control.getBoundingClientRect();
  const viewport = scrollArea.getBoundingClientRect();
  const top = bounds.top - margin - viewport.top;
  return top < 0 ? Math.floor(top) : Math.max(0, Math.ceil(bounds.bottom + margin - viewport.bottom));
}

// 失敗の表示で下がった「条件を消す」を、表示の後に見える位置へ戻す処理を返す。 pyfltr: allow-comment
function keepClearButtonVisible(visibleClearOrigin) {
  const origin = document.activeElement;
  const scrollArea = origin?.id === 'empty-clear-button' && origin.closest('.wi-screen-scroll');
  if (!scrollArea || (origin !== visibleClearOrigin && listViewportShift(origin, scrollArea) !== 0)) return undefined;
  return () => {
    if (document.activeElement !== origin) return;
    const style = getComputedStyle(origin);
    const margin = Math.max(0, parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset));
    const shift = listViewportShift(origin, scrollArea, margin);
    if (shift) scrollArea.scrollBy({top: shift, behavior: 'instant'});
  };
}

function countScopeOf(query) {
  const scope = new URLSearchParams(query);
  scope.delete('page');
  return scope.toString();
}

function showList(payload) {
  const counts = byId('wi-state-counts');
  wiState.entries = Array.isArray(payload.entries) ? payload.entries : [];
  applyPagination(payload);
  const stats = payload.state_counts;
  counts.hidden = !['unstarted', 'waiting', 'processing'].every(key => Number.isInteger(stats?.[key]));
  if (!counts.hidden) {
    // pyfltr: allow-comment 検索中であることは表示モードと検索欄で分かるため前置きを付けず、入力で行の長さと折り返しを変えない。
    counts.replaceChildren(...[
      ['未着手', stats.unstarted], ['待ち', stats.waiting], ['処理中', stats.processing]
    ].map(([name, value]) => {
      const item = document.createElement('span');
      const number = document.createElement('b');
      number.textContent = String(value);
      item.append(`${name} `, number);
      return item;
    }));
  }
  const selected = wiState.entries.find(item => entryKey(item) === entryKey(wiState.currentEntry));
  if (selected) {
    // 保存時の照合に使う本文と優先度を、同じ詳細取得の結果にそろえる。 pyfltr: allow-comment
    wiState.currentEntry = {...wiState.currentEntry, ...selected, priority: wiState.currentEntry.priority};
  }
  const shouldAnnounce = wiState.pendingListAnnouncement;
  wiState.pendingListAnnouncement = false;
  renderEntries(
    Array.isArray(payload.warnings) ? payload.warnings : [],
    shouldAnnounce
  );
  renderWaitingNavigation();
}

const keptQueries = () => ['normal', 'waiting'].map(mode => buildQuery(1, mode).toString());

// lists: 取得を始めた時の`wiState.keptLists`。 pyfltr: allow-comment
function keepList(lists, query, payload) {
  const kept = keptQueries();
  if (kept.includes(query)) lists.set(query, payload);
  if (kept.some(other => other !== query && !wiState.keptLists.has(other))) void prepareOtherLists();
}

// 手元にある一覧を、応答を待たずに表示する。無ければ偽を返す。 pyfltr: allow-comment
export function showKeptList() {
  const query = buildQuery(wiState.currentPage);
  const payload = wiState.keptLists.get(query.toString());
  if (!payload) return false;
  countScope = countScopeOf(query);
  wiState.pendingListAnnouncement = true;
  showList(payload);
  return true;
}

// 表示していない側の一覧を取り直す。失敗しても、切り替えた時の取得が知らせる。 pyfltr: allow-comment
export async function prepareOtherLists() {
  const lists = wiState.keptLists;
  const shown = buildQuery(wiState.currentPage).toString();
  for (const query of keptQueries()) {
    if (query === shown) continue;
    const payload = await api(`/api/entries?${query}`).catch(() => null);
    if (payload) lists.set(query, payload);
  }
}

export async function loadEntries({announce = false, showLoading = true, timing, visibleClearOrigin} = {}) {
  wiState.pendingListAnnouncement = wiState.pendingListAnnouncement || announce;
  const query = buildQuery(wiState.currentPage);
  if (countScope !== countScopeOf(query)) byId('wi-state-counts').hidden = true;
  countScope = countScopeOf(query);
  const target = query.toString();
  const options = {timing, visibleClearOrigin, ...(showLoading ? {showLoading} : {})};
  await (listRead.target === target ? listRead.refresh(options) : listRead.open(target, options));
  return wiState.entries;
}

// 操作の結果を一覧に出す。操作の前に始めた取得の応答は使わない。 pyfltr: allow-comment
export function loadEntriesAfterChange(options) {
  listRead.outdate();
  return loadEntries(options);
}

export function syncNotificationButton() {
  const button = byId('notification-button');
  button.hidden = typeof Notification === 'undefined' || Notification.permission !== 'default';
}

const noticesRead = createCurrentRead({
  target: 'notices',
  // 通知の対象は新規の処理待ち項目だけのため、未終了の項目に限って取得する。全状態の一覧は数MBに及び、
  // 変更通知のたびに取得すると参照の実行枠を占めて画面の操作を待たせる。
  read: (_target, {signal, options}) => api('/api/uwi-notices', {signal, timing: options.timing}),
  show: (payload, {options}) => updateKnownEntries(payload, Boolean(options.notify))
});

export async function refreshKnownEntries({notify = false, timing} = {}) {
  const {error} = await noticesRead.refresh({timing, ...(notify ? {notify} : {})});
  if (error) throw error;
}

// 既知集合はファイル名（スレッド形式のUWIは投稿の鍵も）で持ち、削除後の同名の再登録を通知しない。 pyfltr: allow-comment
async function updateKnownEntries(payload, notify) {
  const rows = Array.isArray(payload.entries) ? payload.entries : [];
  const warnings = payload.warnings ?? [];
  const dirs = new Set(warnings.filter(w => w.unreadable_directory).map(w => w.unreadable_directory));
  const under = (path, dir) => dir === '.' || path === dir || path.startsWith(dir + '/');
  const unknown = new Set(warnings.filter(w => !w.unreadable_directory).map(w => w.filename));
  for (const entry of rows) if (entry.notice_unreadable) unknown.add(entry.filename);
  const allEntries = rows.filter(entry => !unknown.has(entry.filename));
  if (!wiState.knownEntryBaselineReady) {
    wiState.unknownBaselineFilenames = unknown;
    wiState.unknownBaselineDirectories = dirs;
  }
  const unknownPaths = [
    ...warnings.filter(w => !w.unreadable_directory),
    ...rows.filter(entry => entry.notice_unreadable)
  ];
  for (const item of unknownPaths) {
    if ([...wiState.unknownBaselineDirectories].some(dir => under(item.notice_path ?? item.filename, dir))) {
      wiState.unknownBaselineFilenames.add(item.filename);
    }
  }
  const firstReading = entry => wiState.unknownBaselineFilenames.has(entry.filename) ||
    (!wiState.knownEntryFilenames.has(entry.filename) &&
     [...wiState.unknownBaselineDirectories].some(dir => under(entry.notice_path ?? entry.filename, dir)));
  const notifyKeys = entry => entry.answered !== false ? [] : Array.isArray(entry.notify_posts)
    ? entry.notify_posts.map(post => `${entry.filename}#${post}`) : [entry.filename];
  const added = wiState.knownEntryBaselineReady && notify
    ? allEntries.filter(entry => !firstReading(entry) && entry.kind === 'uwi' && PROCESSABLE_STATES.has(entry.state) &&
        notifyKeys(entry).some(key => !wiState.knownEntryFilenames.has(key)))
    : [];
  // Web Pushと同じく1件ずつ通知し、1件目の問いだけを「新規未回答UWI」、それ以外の投稿を「UWIに新しい投稿」とする。 pyfltr: allow-comment
  const notices = added.map(entry => ({
    filename: entry.filename,
    title: Array.isArray(entry.notify_posts) && notifyKeys(entry)
      .some(key => !wiState.knownEntryFilenames.has(key) && key !== `${entry.filename}#${entry.first_post}`)
      ? 'UWIに新しい投稿' : '新規未回答UWI'
  }));
  allEntries.forEach(entry => {
    wiState.knownEntryFilenames.add(entry.filename);
    notifyKeys(entry).forEach(key => wiState.knownEntryFilenames.add(key));
    for (const post of entry.question_posts ?? []) wiState.knownEntryFilenames.add(`${entry.filename}#${post}`);
  });
  for (const name of wiState.unknownBaselineFilenames) {
    if (!unknown.has(name) && (!dirs.size || allEntries.some(entry => entry.filename === name))) wiState.unknownBaselineFilenames.delete(name);
  }
  const remaining = new Set();
  for (const old of wiState.unknownBaselineDirectories) for (const dir of dirs) {
    if (under(old, dir)) remaining.add(old);
    else if (under(dir, old)) remaining.add(dir);
  }
  wiState.unknownBaselineDirectories = remaining;
  wiState.knownEntryBaselineReady = true;
  if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return;
  if (notices.length) await showPageNotifications(notices);
}

export async function enableNotifications() {
  if (typeof Notification === 'undefined') return;
  await (Notification.requestPermission());
  syncNotificationButton();
}

function repositoryOptionNames(values, shortNames = wiState.repoNames) {
  return values.map(value => repositoryName(value, value, shortNames));
}

function replaceOptions(select, values, firstLabel, getNames = entries => entries, {keepMissing = true} = {}) {
  const selected = select.value;
  if (keepMissing && selected && !values.includes(selected)) values = [...values, selected];
  select.replaceChildren();
  const first = document.createElement('option');
  first.value = '';
  first.textContent = firstLabel;
  select.append(first);
  const labels = getNames(values);
  values.forEach((value, index) => {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = labels[index];
    select.append(option);
  });
  select.value = values.includes(selected) ? selected : '';
}

// 系統を登録したrepositoryがある場合だけ、系統で限定する欄を出す。選択肢は登録した系統の和集合とする。
function renderBranchFilter() {
  const select = byId('target-branch-filter');
  const branches = [...new Set(Object.values(wiState.branchRegistry).flatMap(item => item.branches))];
  const registered = branches.length > 0;
  byId('target-branch-filter-label').hidden = !registered;
  select.hidden = !registered;
  replaceOptions(select, registered ? branches : [], 'all');
}

const branchesRead = createCurrentRead({
  screen: 'wi', key: 'branches', message: 'ブランチ候補を取得できません。', target: 'branches',
  read: (_target, {signal, options}) => api('/api/branches', {signal, timing: options.timing}),
  show: payload => {
    wiState.branchRegistry = payload.repositories ?? {};
    renderBranchFilter();
    updateCreateBranchChoices();
  }
});

export function loadBranchRegistry({timing} = {}) {
  return branchesRead.refresh({timing});
}

function renderCreateRepoOptions({registered_repos = [], repo_names = {}}) {
  replaceOptions(byId('create-target'), orderedRepositories(registered_repos), '選択してください',
    values => repositoryOptionNames(values, repo_names), {keepMissing: false});
  updateCreateBranchChoices();
}

document.addEventListener("atk-repository-order", () => void loadTargetRepos());

const reposRead = createCurrentRead({
  screen: 'wi', key: 'repos', message: 'リポジトリ候補を取得できません。',
  read: (state, {signal, options}) => api(`/api/repos?status=${encodeURIComponent(state)}`, {signal, timing: options.timing}),
  show: payload => {
    renderCreateRepoOptions(payload);
    if (byId('state-filter').value !== reposRead.target) return false;
    const repos = Array.isArray(payload.repos) ? payload.repos : [];
    wiState.repoNames = payload.repo_names ?? {};
    wiState.repoCandidates = repos;
    replaceOptions(byId('target-filter'), orderedRepositories(repos), 'all', values => {
      const labels = repositoryOptionNames(values);
      const counts = new Map();
      for (const label of labels) counts.set(label, (counts.get(label) || 0) + 1);
      return labels.map((label, i) => counts.get(label) > 1 ? values[i] : label);
    });
    refreshRepositoryDisplays();
    return true;
  }
});

export function loadTargetRepos({timing} = {}) {
  const state = byId('state-filter').value;
  return reposRead.target === state ? reposRead.refresh({timing}) : reposRead.open(state, {timing});
}

export async function clearFilters({timing, mode = 'normal'} = {}) {
  const origin = document.activeElement;
  const scrollArea = origin?.id === 'empty-clear-button' && origin.closest('.wi-screen-scroll');
  const visibleClearOrigin = scrollArea && listViewportShift(origin, scrollArea) === 0 ? origin : null;
  cancelSearchTimer();
  const operation = beginUserListOperation();
  byId('search-input').value = '';
  byId('kind-filter').value = 'all';
  byId('state-filter').value = 'all';
  byId('period-filter').value = 'all';
  byId('answer-filter').value = 'all';
  byId('target-filter').value = '';
  byId('target-branch-filter').value = '';
  byId('source-filter').value = 'all';
  byId('merge-pending-filter').value = 'all';
  byId('cooldown-filter').value = 'all';
  byId('priority-filter').value = 'all';
  setDisplayMode(mode);
  wiState.currentPage = 1;
  wiState.pagination.page = 1;
  try {
    await (loadTargetRepos({timing}));
    if (!isCurrentUserListOperation(operation)) return;
    await (loadEntries({announce: true, timing, visibleClearOrigin}));
  } finally {
    endUserListOperation(operation);
  }
}
