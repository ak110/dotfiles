import {
  KIND_LABELS, STATE_LABELS, TERMINAL_STATES, byId, entryKey, isPlainPrimaryClick, repositoryName, wiState
} from "./wi_state.js";
import {
  BASE_PATH, SERVE_HOST, WI_ROOT, diagnostic, renderList, renderWarnings, withNextAction
} from "./common.js";
import {
  selectEntry
} from "./wi_detail.js";
import {
  showCopyFailure
} from "./wi_feedback.js";
import {bindCopyButton} from "./copy_button.js";
import {openedAsTarget, replaceUrl} from "./shell.js";
import {decorateWiReferences, entryPageUrl} from "./wi_reference.js";
import {
  loadEntries, renderPagination
} from "./wi_list.js";

function unansweredQuestion(entry) {
  return entry.kind === 'uwi' && entry.answered === false && !TERMINAL_STATES.has(entry.state);
}
export function stateLabel(state) { return STATE_LABELS[state] || state || '不明'; }
function displayState(entry) {
  if (entry.state === 'inbox' && Date.parse(entry.cooldown_until) > Date.now()) return 'cooldown';
  if (entry.state === 'inbox' && entry.kind === 'uwi' && entry.answered === true) return 'answered';
  return entry.state;
}
export function entryStateText(entry) {
  return STATE_LABELS[displayState(entry)] || STATE_LABELS.unknown;
}

const DISPLAY_REASONS = {
  'dependency-unmet-internal': 'blocked',
  'dependency-unmet-external': 'blocked',
  'release-pending': 'blocked',
  'rework-elsewhere': 'blocked',
};

// UWIの回答待ち、公開後の確認の公開待ち、ブランチを渡した場所の直し待ちも、依存の未充足と同じく、ユーザーが一覧で区別する必要はないため`blocked`にまとめる。
// pyfltr: allow-comment(判断の理由)
function blockedLabel(entry) {
  if (!entry.blocked_reason || entry.blocked_reason === 'cooldown-until') return '';
  if (entry.startable_together) return '一括着手可';
  return DISPLAY_REASONS[entry.blocked_reason] || entry.blocked_reason;
}

// 同じ文字でも書き直すと、選択中の文字が外れる。 pyfltr: allow-comment(外部制約)
function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function updateEntryStateDisplay(entry, button, badge, title, repository) {
  const state = displayState(entry);
  const label = entryStateText(entry);
  setText(badge, label);
  badge.dataset.cooldown = String(state === 'cooldown');
  button.setAttribute(
    'aria-label',
    [entry.filename, label, entry.merge_pending === true ? '取り込み待ち' : '', blockedLabel(entry), entry.target_branch,
      entry.priority, entry.plan ? 'plan' : '', unansweredQuestion(entry) ? 'unanswered' : '',
      entry.unconfirmed_reply === true ? '未確認の返事' : '',
      KIND_LABELS[entry.kind] || KIND_LABELS.unknown, repository.textContent, title]
      .filter(Boolean).join('、')
  );
}

export function refreshCooldownDisplays() {
  clearTimeout(wiState.cooldownTimer);
  for (const {entry, button, badge, title, repository} of wiState.entryStateDisplays.values()) {
    updateEntryStateDisplay(entry, button, badge, title, repository);
  }
  if (wiState.currentEntry) {
    byId('detail-state').textContent = entryStateText(wiState.currentEntry);
    if (byId('delete-dialog').open) byId('delete-state').textContent = entryStateText(wiState.currentEntry);
  }
  const remaining = [...wiState.entries, ...(wiState.currentEntry ? [wiState.currentEntry] : [])]
    .filter(entry => entry.state === 'inbox')
    .map(entry => Date.parse(entry.cooldown_until)).filter(value => value > Date.now());
  if (remaining.length) {
    const next = Math.min(...remaining);
    wiState.cooldownTimer = setTimeout(() => {
      refreshCooldownDisplays();
      if (Date.now() >= next) void loadEntries({showLoading: false});
    }, Math.min(next - Date.now(), 2147483647));
  }
}

function appendCell(row, className) {
  const cell = document.createElement('span');
  cell.className = className;
  row.append(cell);
  return cell;
}

function appendTextCell(row, className, value) {
  const cell = appendCell(row, className);
  cell.textContent = value || '—';
  return cell;
}

export const STATUS_CHIP_KINDS = Object.freeze({
  state: 'state-badge',
  mergePending: 'merge-pending-badge',
  blocked: 'blocked-badge',
  branch: 'branch-badge',
  priority: 'priority-badge',
  plan: 'plan-badge',
  unanswered: 'attention-badge unanswered-badge',
});

function appendChip(status, kind, text) {
  return appendTextCell(status, `status-chip ${STATUS_CHIP_KINDS[kind]}`, text);
}

export function entryTitle(entry) {
  return entry.summary?.replace(/^#{1,6}\s+/, '') || entry.filename;
}

export function entrySelectionFromUrl() {
  const currentLocation = globalThis.location;
  if (!currentLocation || currentLocation.pathname !== `${BASE_PATH}/`) return null;
  const query = new URLSearchParams(currentLocation.search);
  const filename = query.get('filename');
  return filename ? {filename} : null;
}

const CONDITION_CONTROLS = {
  type: 'kind-filter', status: 'state-filter', period: 'period-filter', answered: 'answer-filter',
  target_repo: 'target-filter', target_branch: 'target-branch-filter', source: 'source-filter',
  merge_pending: 'merge-pending-filter', cooldown: 'cooldown-filter', priority: 'priority-filter'
};
// 候補を後から取得する欄。取得の前はURLの値を選べないため、候補へ足す。 pyfltr: allow-comment(判断の理由)
const LOADED_CONDITIONS = new Set(['target_repo', 'target_branch']);

export function resetConditions() {
  byId('search-input').value = '';
  for (const [name, id] of Object.entries(CONDITION_CONTROLS)) byId(id).value = LOADED_CONDITIONS.has(name) ? '' : 'all';
}

function listPageUrl(filename) {
  const query = new URLSearchParams();
  if (wiState.displayMode !== 'normal') query.set('view', wiState.displayMode);
  if (wiState.displayMode === 'search') {
    for (const [name, id] of Object.entries(CONDITION_CONTROLS)) {
      const {value} = byId(id);
      if (value && value !== 'all') query.set(name, value);
    }
    const text = byId('search-input').value.trim();
    if (text) query.set('q', text);
  }
  if (wiState.currentPage > 1) query.set('page', String(wiState.currentPage));
  if (filename) query.set('filename', filename);
  return `${BASE_PATH}/${query.size ? `?${query}` : ''}`;
}

export function openedEntryUrl(entry) { return listPageUrl(entry.filename); }

export function writeListUrl(filename = entrySelectionFromUrl()?.filename) {
  if (globalThis.location?.pathname === `${BASE_PATH}/`) replaceUrl(listPageUrl(filename));
}

export function restoreListFromUrl() {
  if (globalThis.location?.pathname !== `${BASE_PATH}/`) return false;
  if (openedAsTarget()) {
    writeListUrl();
    return false;
  }
  const query = new URLSearchParams(location.search);
  const shown = new URL(listPageUrl(query.get('filename')), location.href).searchParams;
  query.sort();
  shown.sort();
  if (query.toString() === shown.toString()) return false;
  const mode = ['search', 'waiting'].includes(query.get('view')) ? query.get('view') : 'normal';
  if (mode === 'search') {
    resetConditions();
    for (const [name, id] of Object.entries(CONDITION_CONTROLS)) {
      const value = query.get(name);
      const select = byId(id);
      if (!value) continue;
      if ([...select.options].some(option => option.value === value)) select.value = value;
      else if (LOADED_CONDITIONS.has(name)) select.add(new Option(value, value, false, true));
    }
  }
  byId('search-input').value = mode === 'search' ? query.get('q') ?? '' : '';
  const page = Number(query.get('page'));
  wiState.currentPage = Number.isSafeInteger(page) && page > 0 ? page : 1;
  wiState.pagination.page = wiState.currentPage;
  setDisplayMode(mode, {openOptions: !query.has('q') || Object.keys(CONDITION_CONTROLS).some(name => query.has(name))});
  return true;
}

function renderRepositoryCell(cell, entry) {
  const identifier = entry.target_repo_id || entry.target_repo;
  setText(cell, (wiState.repoNames === null && entry.target_repo_name) || repositoryName(identifier, entry.target_repo) || '');
  if (cell.textContent) cell.setAttribute('aria-label', `target_repo: ${cell.textContent}`);
  else cell.removeAttribute('aria-label');
}

export function refreshRepositoryDisplays() {
  const entries = new Map(wiState.entries.map(entry => [entryKey(entry), entry]));
  for (const row of byId('entry-list').querySelectorAll('.entry-row')) {
    const entry = entries.get(row.querySelector('.entry-select')?.dataset.key);
    if (!entry) continue;
    renderRepositoryCell(row.querySelector('.target-repo-cell'), entry);
    const display = wiState.entryStateDisplays.get(entryKey(entry));
    if (display) updateEntryStateDisplay(display.entry, display.button, display.badge, display.title, display.repository);
  }
  renderEffectiveConditions();
}

function renderEntry(entry) {
  const item = document.createElement('li');
  item.className = 'entry-row list-row ui-table-row';
  item.dataset.terminal = String(TERMINAL_STATES.has(entry.state) && entry.unconfirmed_reply !== true);
  item.setAttribute('role', 'row');
  const button = document.createElement('a');
  button.href = entryPageUrl(entry);
  button.className = 'entry-select';
  button.dataset.key = entryKey(entry);
  button.dataset.kind = entry.kind || 'unknown';
  const unanswered = unansweredQuestion(entry);
  button.dataset.unansweredUwi = String(unanswered);
  button.dataset.unconfirmedReply = String(entry.unconfirmed_reply === true);

  const title = entryTitle(entry);
  const summary = title === entry.filename ? '' : title;
  const filename = appendCell(item, 'filename-cell');
  button.textContent = entry.filename;
  filename.append(button);
  const status = appendCell(item, 'status-cell ui-cluster');
  status.dataset.density = 'compact';
  const kind = appendTextCell(item, 'entry-kind', KIND_LABELS[entry.kind] || KIND_LABELS.unknown);
  const targetRepo = appendCell(item, 'target-repo-cell');
  if (entry.target_repo) {
    targetRepo.title = entry.target_repo;
    button.title = entry.target_repo;
  }
  const summaryCell = appendCell(item, 'summary-cell text-clip');
  summaryCell.dataset.line = '';
  summaryCell.textContent = summary;
  if (summary) summaryCell.title = summary;
  for (const cell of [filename, kind, status, targetRepo, summaryCell]) cell.setAttribute('role', 'cell');
  const badge = appendChip(status, 'state', entryStateText(entry));
  badge.dataset.state = entry.state;
  if (entry.merge_pending === true) appendChip(status, 'mergePending', '取り込み待ち').dataset.state = 'warning';
  const waiting = blockedLabel(entry);
  if (waiting) appendChip(status, 'blocked', waiting).dataset.state = 'warning';
  if (entry.target_branch) appendChip(status, 'branch', entry.target_branch).title = `ブランチ: ${entry.target_branch}`;
  if (entry.priority) appendChip(status, 'priority', entry.priority);
  if (entry.plan) appendChip(status, 'plan', 'plan');
  if (unanswered) appendChip(status, 'unanswered', 'unanswered').dataset.state = 'warning';
  button.addEventListener('click', event => {
    if (!isPlainPrimaryClick(event) || button.target) return;
    event.preventDefault();
    history.pushState({atkEntry: true}, '', openedEntryUrl(entry));
    void selectEntry(entry, button);
  });
  item.addEventListener('click', event => {
    if (!isPlainPrimaryClick(event) || event.target.closest('a, button') || getSelection()?.toString()) return;
    button.click();
  });
  const copy = document.createElement('button');
  copy.type = 'button';
  copy.className = 'entry-copy button-icon button-text';
  copy.title = 'ファイル名をコピー';
  copy.setAttribute('aria-label', `${entry.filename}のファイル名をコピー`);
  bindCopyButton(copy, {
    key: `entry:${entryKey(entry)}`, label: () => entry.filename, read: () => entry.filename,
    status: byId('result-status'), fail: showCopyFailure
  });
  const copyCell = appendCell(item, 'row-copy-cell');
  copyCell.setAttribute('role', 'cell');
  copyCell.append(copy);
  return {item, entry, button, badge, title: summary, repository: targetRepo, summary: summaryCell};
}

function showEntry(entry, shown) {
  const key = entryKey(entry);
  const display = JSON.stringify(shown?.entry) === JSON.stringify(entry) ? shown : renderEntry(entry);
  const {item, button, badge, title, repository, summary} = display;
  if (wiState.detailPendingKeys.has(key)) item.setAttribute('aria-busy', 'true');
  else item.removeAttribute('aria-busy');
  button.setAttribute('aria-current', String(entryKey(wiState.currentEntry) === key));
  renderRepositoryCell(repository, entry);
  updateEntryStateDisplay(entry, button, badge, title, repository);
  if (title) decorateWiReferences(summary, {filename: entry.filename});
  wiState.entryStateDisplays.set(key, display);
  return item;
}

const PERIOD_LABELS = {'2w': '直近2週間', '4w': '直近4週間', '8w': '直近8週間'};

function hasNonStateFilters() {
  const query = buildQuery();
  return query.has('q') || query.get('type') !== 'all' || query.get('answered') !== 'all' ||
    query.has('target_repo') || query.has('target_branch') || query.has('source') ||
    query.has('merge_pending') || query.has('cooldown') || query.has('priority');
}

let emptyClearable = false;

function showEmptyClear() {
  const button = byId('empty-clear-button');
  // 条件の欄を開いている間は、欄の下に同じ操作がある。押した直後は、読み込みに失敗した時に押し直せるよう、
  // フォーカスのあるボタンを消さない。 pyfltr: allow-comment(判断の理由)
  button.hidden = !emptyClearable || !byId('wi-filter-options').hidden && document.activeElement !== button;
}

export function emptyListTarget() {
  return ['empty-clear-button', 'clear-filters-button', 'empty-all-states-button', 'empty-all-periods-button', 'empty-create-button']
    .map(byId).find(button => !button.hidden) || byId('search-input');
}

function renderEmptyState() {
  const empty = byId('empty-state');
  const message = byId('empty-state-message');
  const allStates = byId('empty-all-states-button');
  const allPeriods = byId('empty-all-periods-button');
  const create = byId('empty-create-button');
  empty.hidden = wiState.entries.length !== 0;
  emptyClearable = false;
  showEmptyClear();
  allStates.hidden = true;
  allPeriods.hidden = true;
  create.hidden = true;
  if (wiState.entries.length) return;
  if (wiState.displayMode === 'waiting') {
    message.textContent = '判断待ちの質問と、未確認の報告・返事はありません。';
    return;
  }
  const query = buildQuery();
  const periodLabel = PERIOD_LABELS[query.get('period')];
  allPeriods.hidden = !periodLabel;
  if (hasNonStateFilters() || !['active', 'all'].includes(query.get('status'))) {
    message.textContent = '条件に一致する項目はありません。';
    emptyClearable = true;
    showEmptyClear();
  } else if (query.get('status') === 'active') {
    message.textContent = periodLabel ? `${periodLabel}に作成された対応中の項目はありません。` : '対応中の項目はありません。';
    allStates.hidden = false;
  } else if (periodLabel) {
    message.textContent = `${periodLabel}に作成された項目はありません。`;
  } else {
    message.textContent = '項目はまだありません。';
    create.hidden = false;
  }
}

function renderListWarnings(lines) {
  renderWarnings(byId('list-warning'), lines);
  const summary = byId('list-warning-summary');
  const text = `一覧から除外したファイルの警告: ${lines.length}件`;
  if (summary.textContent !== text) summary.textContent = text;
  byId('list-warning-box').hidden = lines.length === 0;
}

export function renderEntries(warnings = [], announce = false) {
  const list = byId('entry-list');
  const shown = wiState.entryStateDisplays;
  wiState.entryStateDisplays = new Map();
  const emptyClear = byId('empty-clear-button');
  const emptyClearWasFocused = document.activeElement === emptyClear;
  renderEmptyState();
  const lowCount = wiState.entries.filter(entry => entry.priority === 'low').length;
  const firstLow = wiState.entries.findIndex(entry => entry.priority === 'low');
  const rows = lowCount ? [
    ...wiState.entries.slice(0, firstLow), {lowHeading: true}, ...wiState.entries.slice(firstLow)
  ] : wiState.entries;
  renderList(list, rows, row => row.lowHeading ? 'low-heading' : entryKey(row), row => {
    if (!row.lowHeading) return showEntry(row, shown.get(entryKey(row)));
    const heading = document.createElement('div');
    heading.className = 'ui-table-row';
    heading.setAttribute('role', 'row');
    const cell = appendCell(heading, 'secondary-text');
    cell.setAttribute('role', 'cell');
    cell.textContent = `priority: low（このページ ${lowCount}件）`;
    return heading;
  }, {whenEmpty: rows.length ? () => byId('search-input') : emptyListTarget});
  refreshCooldownDisplays();
  renderPagination();
  renderEffectiveConditions();
  renderListWarnings(warnings.map(item => diagnostic(
    'WI', SERVE_HOST, item.path || `${WI_ROOT} / ${item.state}/${item.filename}`,
    withNextAction(`一覧から除外したファイル: ${item.reason}`, item.next_action)
  )));
  if (emptyClearWasFocused && emptyClear.hidden) byId('search-input').focus();
  if (announce) {
    byId('result-status').textContent = wiState.entries.length ? `${wiState.entries.length}件を表示` : '一致する項目はありません';
  }
}

export function buildQuery(page = wiState.currentPage, mode = wiState.displayMode) {
  const parameters = new URLSearchParams();
  if (mode === 'waiting') {
    parameters.set('view', 'waiting');
    parameters.set('page', String(page));
    return parameters;
  }
  if (mode === 'normal') {
    return new URLSearchParams({view: 'normal', type: 'all', status: 'active', answered: 'all', page: String(page)});
  }
  parameters.set('type', byId('kind-filter').value);
  parameters.set('status', byId('state-filter').value);
  parameters.set('answered', byId('answer-filter').value);
  parameters.set('period', byId('period-filter').value);
  if (byId('merge-pending-filter').value !== 'all') parameters.set('merge_pending', byId('merge-pending-filter').value);
  if (byId('cooldown-filter').value !== 'all') parameters.set('cooldown', byId('cooldown-filter').value);
  if (byId('priority-filter').value !== 'all') parameters.set('priority', byId('priority-filter').value);
  const source = byId('source-filter').value;
  const values = {
    target_repo: byId('target-filter').value,
    target_branch: byId('target-branch-filter').value,
    source: source === 'all' ? '' : source,
    q: byId('search-input').value.trim()
  };
  Object.entries(values).forEach(([name, value]) => { if (value) parameters.set(name, value); });
  parameters.set('page', String(page));
  return parameters;
}

function renderEffectiveConditions() {
  const query = buildQuery();
  const labels = [];
  if (wiState.displayMode === 'search') {
    const state = query.get('status');
    const period = PERIOD_LABELS[query.get('period')];
    if (state !== 'all') labels.push(`state: ${stateLabel(state)}`);
    if (period) labels.push(period);
  }
  for (const [key, label] of [['type', 'type'], ['answered', 'answered'],
    ['target_repo', 'target_repo'], ['target_branch', 'target_branch'], ['source', 'source'],
    ['merge_pending', 'merge_branch'], ['cooldown', 'cooldown'], ['priority', 'priority']]) {
    const value = query.get(key);
    if (value && !(value === 'all' && ['type', 'answered'].includes(key))) {
      const displayValue = key === 'target_repo' ? byId('target-filter').selectedOptions[0].textContent : value;
      labels.push(`${label}: ${displayValue}`);
    }
  }
  const status = byId('wi-effective-conditions');
  status.textContent = labels.join('、');
  // 条件の欄が開いている間は、選択欄が同じ条件を示しているため出さない。 pyfltr: allow-comment(判断の理由)
  status.hidden = !labels.length || !byId('wi-filter-options').hidden;
}

export function setDisplayMode(mode, {openOptions = true} = {}) {
  if (wiState.displayMode !== mode) byId('wi-state-counts').hidden = true;
  const options = byId('wi-filter-options');
  const open = mode === 'search' && (openOptions || !options.hidden);
  wiState.displayMode = mode;
  byId('wi-mode-normal').checked = mode === 'normal';
  byId('wi-mode-search').checked = mode === 'search';
  byId('wi-mode-waiting').checked = mode === 'waiting';
  options.hidden = !open;
  byId('clear-filters-button').hidden = !open;
  showEmptyClear();
  renderEffectiveConditions();
}
