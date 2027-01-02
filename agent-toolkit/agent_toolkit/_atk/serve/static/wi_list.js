import {BASE_PATH, contentShown, hurryReads, orderedRepositories} from "./common.js";
import {createCurrentRead} from "./current_read.js";
import {focusStayedOn} from "./focus_keeper.js";
import {recheckPush, showPageNotifications} from "./wi_push.js";
import {
  ENTRY_PAGE_SIZE, PROCESSABLE_STATES, byId, repositoryName, wiState
} from "./wi_state.js";
import {
  reloadFromExternalChange
} from "./wi.js";
import {
  buildQuery, refreshRepositoryDisplays, renderEntries, resetConditions, setDisplayMode, writeListUrl
} from "./wi_list_render.js";
import {
  api, resolveFailure, setGlobalError
} from "./wi_feedback.js";
import {savedDestination} from "./wi_detail_controls.js";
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
    void loadEntries({showLoading: false});
  }
}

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
  const known = wiState.pagination.total_count !== null;
  status.textContent = known ? `ページ ${page} / ${pageCount}（全${wiState.pagination.total_count}件）` : '';
  const busy = Boolean(wiState.listMovePending || wiState.userListOperation);
  for (const [button, unavailable] of [[previous, busy || page <= 1], [next, busy || page >= pageCount]]) {
    button.disabled = false;
    if (unavailable) button.setAttribute('aria-disabled', 'true');
    else button.removeAttribute('aria-disabled');
  }
  const current = known ? `（現在${page}ページ）` : '';
  previous.setAttribute('aria-label', `前のページ${current}`);
  next.setAttribute('aria-label', `次のページ${current}`);
}

export async function movePage(offset) {
  if (wiState.listMovePending || wiState.userListOperation) return;
  const targetPage = Math.min(
    Math.max(1, wiState.currentPage + offset),
    wiState.pagination.page_count || 1
  );
  if (targetPage === wiState.currentPage) return;
  wiState.currentPage = targetPage;
  writeListUrl();
  pageMoved = true;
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
let pageMoved = false;

// 更新通知の購読より先に読むと、間の変更に気付けない。前回の内容は、購読を待たずに出す。 pyfltr: allow-comment(判断の理由)
async function readOpening(path, {signal, options, kept}) {
  if (!kept) await wiState.subscribed;
  return api(path, {signal, timing: options.timing, prompt: options.prompt, ...(kept ? {kept} : {})});
}

const listRead = createCurrentRead({
  screen: 'wi', key: 'list', message: 'WI一覧を取得できません。', kept: true,
  read: async (query, context) => {
    const lists = wiState.keptLists;
    return {lists, payload: await readOpening(`/api/entries?${query}`, context)};
  },
  show: ({lists, payload}, {kept}) => {
    contentShown('wi', {kept});
    if (kept) {
      showList(payload);
      return;
    }
    resolveFailure('list');
    showList(payload);
    if (pageMoved) byId('entry-list').closest('.entry-pane').scrollIntoView({block: 'start', behavior: 'instant'});
    pageMoved = false;
    keepList(lists, listRead.target, payload);
  },
  refuse: error => {
    wiState.pendingListAnnouncement = false;
    setGlobalError(error.message, 'list');
  },
  beforeNotice: (_error, {options}) => {
    wiState.pendingListAnnouncement = true;
    return keepClearButtonVisible(options.visibleClearOrigin);
  },
  onBusy: ({reading, opening, options, queued}) => {
    wiState.listRequestPending = reading;
    // 自動の読み直しの間もページを移れるように、開いている一覧の読み直しは含めない。 pyfltr: allow-comment(判断の理由)
    wiState.listMovePending = opening;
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
  const shouldAnnounce = wiState.pendingListAnnouncement;
  wiState.pendingListAnnouncement = false;
  renderEntries(
    Array.isArray(payload.warnings) ? payload.warnings : [],
    shouldAnnounce
  );
  renderWaitingNavigation();
}

const keptQueries = () => ['normal', 'waiting'].map(mode => buildQuery(1, mode).toString());

function keepList(lists, query, payload) {
  const kept = keptQueries();
  if (kept.includes(query)) lists.set(query, payload);
  if (kept.some(other => other !== query && !wiState.keptLists.has(other))) void prepareOtherLists();
}

export function showKeptList() {
  const query = buildQuery(wiState.currentPage);
  const payload = wiState.keptLists.get(query.toString());
  if (!payload) return false;
  countScope = countScopeOf(query);
  wiState.pendingListAnnouncement = true;
  showList(payload);
  return true;
}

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
  const options = {timing, visibleClearOrigin, ...(showLoading ? {showLoading} : {}), ...(announce ? {prompt: true} : {})};
  if (announce) hurryReads('wi');
  await (listRead.target === target ? listRead.refresh(options) : listRead.open(target, options));
  return wiState.entries;
}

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
  // 全状態の一覧は数MBに及び、変更通知のたびに取得すると参照の実行枠を占めて画面の操作を待たせる。
  // pyfltr: allow-comment(判断の理由)
  read: (_target, {signal, options}) => api('/api/uwi-notices', {signal, timing: options.timing}),
  show: (payload, {options}) => updateKnownEntries(payload, Boolean(options.notify))
});

export async function refreshKnownEntries({notify = false, timing} = {}) {
  const {error} = await noticesRead.refresh({timing, ...(notify ? {notify} : {})});
  if (error) throw error;
}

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
  const notices = added.map(entry => ({
    filename: entry.filename,
    tag: JSON.stringify([BASE_PATH, entry.filename, entry.notify_posts?.[0]]),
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
  const button = byId('notification-button');
  const focused = document.activeElement === button;
  await (Notification.requestPermission());
  syncNotificationButton();
  await recheckPush();
  if (!focused || !button.hidden || !focusStayedOn(button)) return;
  const subscribe = byId('push-subscribe-button');
  (subscribe.hidden ? byId('refresh-button') : subscribe).focus();
}

function repositoryOptionNames(values, shortNames = wiState.repoNames) {
  return values.map(value => repositoryName(value, value, shortNames));
}

function replaceOptions(select, values, firstLabel, getNames = entries => entries) {
  const selected = select.value;
  if (selected && !values.includes(selected)) values = [...values, selected];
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

function renderBranchFilter() {
  const select = byId('target-branch-filter');
  const branches = [...new Set(Object.values(wiState.branchRegistry).flatMap(item => item.branches))];
  const registered = branches.length > 0;
  byId('target-branch-filter-label').hidden = !registered;
  select.hidden = !registered;
  replaceOptions(select, registered ? branches : [], 'all');
}

const branchesRead = createCurrentRead({
  screen: 'wi', key: 'branches', message: 'ブランチ候補を取得できません。', target: 'branches', kept: true,
  read: (_target, context) => {
    wiState.branchesReady = false;
    return readOpening('/api/branches', context);
  },
  show: (payload, {kept}) => {
    wiState.branchesReady = !kept;
    wiState.branchRegistry = payload.repositories ?? {};
    renderBranchFilter();
    updateCreateBranchChoices();
  }
});

export function loadBranchRegistry({timing} = {}) {
  return branchesRead.refresh({timing});
}

export function renderDestinationOptions() {
  const saved = savedDestination(wiState.currentEntry);
  const chosen = wiState.detailChosen.target_repo ?? saved;
  const {values, names} = wiState.registeredRepos;
  const options = [...new Set([saved, chosen])].filter(value => value && !values.includes(value)).concat(values).map(value => [repositoryName(value, value, names), value]);
  const select = byId('destination-select');
  const key = JSON.stringify(options);
  if (select.dataset.options !== key) select.replaceChildren(...options.map(option => new Option(...option)));
  select.dataset.options = key;
  select.value = chosen;
}

function renderCreateRepoOptions({registered_repos = [], repo_names = {}}, kept) {
  wiState.registeredRepos = {values: orderedRepositories(registered_repos), names: repo_names, ready: !kept};
  replaceOptions(byId('create-target'), wiState.registeredRepos.values, byId('create-kind').value === 'uwi' ? '選択してください' : 'おまかせ',
    values => repositoryOptionNames(values, repo_names));
  updateCreateBranchChoices();
  renderDestinationOptions();
}

document.addEventListener("atk-repository-order", () => void loadTargetRepos());

const reposRead = createCurrentRead({
  screen: 'wi', key: 'repos', message: 'リポジトリ候補を取得できません。', kept: true,
  read: (state, context) => {
    wiState.registeredRepos.ready = false;
    return readOpening(`/api/repos?status=${encodeURIComponent(state)}`, context);
  },
  show: (payload, {kept}) => {
    renderCreateRepoOptions(payload, kept);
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

// 表示モード・条件・ページを保ったまま読み直す。 pyfltr: allow-comment(判断の理由)
export async function reloadListInPlace({timing} = {}) {
  const operation = beginUserListOperation();
  try {
    const listed = loadEntries({announce: true, timing});
    void loadTargetRepos({timing});
    await listed;
  } finally {
    endUserListOperation(operation);
  }
}

export async function clearFilters({timing, mode = 'normal'} = {}) {
  const origin = document.activeElement;
  const scrollArea = origin?.id === 'empty-clear-button' && origin.closest('.wi-screen-scroll');
  const visibleClearOrigin = scrollArea && listViewportShift(origin, scrollArea) === 0 ? origin : null;
  cancelSearchTimer();
  const operation = beginUserListOperation();
  resetConditions();
  setDisplayMode(mode);
  wiState.currentPage = 1;
  wiState.pagination.page = 1;
  writeListUrl();
  try {
    const listed = loadEntries({announce: true, timing, visibleClearOrigin});
    void loadTargetRepos({timing});
    await listed;
  } finally {
    endUserListOperation(operation);
  }
}
