// WI一覧の行・状態・条件の描画と検索パラメーター。
import {
  KIND_LABELS, STATE_LABELS, TERMINAL_STATES, byId, entryKey, isPlainPrimaryClick, repositoryCollisionNames, repositoryName, wiState
} from "./wi_state.js";
import {
  BASE_PATH, SERVE_HOST, WI_ROOT, diagnostic, renderList, renderWarnings
} from "./common.js";
import {
  entryButtonForKey, selectEntry
} from "./wi_detail.js";
import {
  api, runPending, setGlobalError, setTextMessage, withNextAction
} from "./wi_feedback.js";
import {decorateWiReferences, entryPageUrl} from "./wi_reference.js";
import {
  loadEntries, renderPagination
} from "./wi_list.js";

function kindLabel(kind) { return KIND_LABELS[kind] || '種別不明'; }
function unansweredQuestion(entry) {
  return entry.kind === 'uwi' && entry.answered === false && !TERMINAL_STATES.has(entry.state);
}
export function stateLabel(state) { return STATE_LABELS[state] || state || '不明'; }
// inboxの回答済みuwiは表示だけをansweredにし、色は保存状態inboxのバッジと同じにする。
// 状態フィルター・件数・操作の可否は保存状態で判定する。
function displayState(entry) {
  if (entry.state === 'inbox' && Date.parse(entry.cooldown_until) > Date.now()) return 'cooldown';
  if (entry.state === 'inbox' && entry.kind === 'uwi' && entry.answered === true) return 'answered';
  return entry.state;
}
export function entryStateText(entry) {
  return STATE_LABELS[displayState(entry)] || STATE_LABELS.unknown;
}

const DISPLAY_REASONS = {'dependency-unmet-internal': 'blocked', 'dependency-unmet-external': 'blocked'};

// UWIの回答待ちも依存の未充足と同じく、ユーザーが一覧で区別する必要はないため`blocked`にまとめる。 pyfltr: allow-comment
function blockedLabel(entry) {
  if (!entry.blocked_reason || entry.blocked_reason === 'cooldown-until') return '';
  return DISPLAY_REASONS[entry.blocked_reason] || entry.blocked_reason;
}

function updateEntryStateDisplay(entry, button, badge, title) {
  const state = displayState(entry);
  const label = entryStateText(entry);
  badge.textContent = label;
  badge.dataset.cooldown = String(state === 'cooldown');
  button.setAttribute(
    'aria-label',
    [entry.filename, entry.target_repo || '対象なし', KIND_LABELS[entry.kind] || KIND_LABELS.unknown,
      label, blockedLabel(entry), entry.plan ? 'plan' : '', entry.target_branch ? `系統 ${entry.target_branch}` : '',
      entry.important === true ? 'important' : '',
      unansweredQuestion(entry) ? 'unanswered' : '', title]
      .filter(Boolean).join('、')
  );
}

export function refreshCooldownDisplays() {
  clearTimeout(wiState.cooldownTimer);
  for (const {entry, button, badge, title} of wiState.entryStateDisplays.values()) {
    updateEntryStateDisplay(entry, button, badge, title);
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
    // setTimeoutが扱える遅延の範囲で予約し、長い期限は次の予約で再判定する。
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

// 一覧は再読込のたびに全行を再生成するため、コピー直後の表示は項目の識別子に対応付けて保持する。
const COPIED_LABEL_MS = 2000;
const copiedLabelDeadlines = new Map();

function renderRepositoryCell(cell, entry, collisions) {
  const identifier = entry.target_repo_id || entry.target_repo;
  const name = (wiState.repoNames === null && entry.target_repo_name) || repositoryName(identifier, entry.target_repo);
  cell.textContent = name;
  if (typeof identifier === 'string' && collisions.has(name)) {
    appendTextCell(cell, 'target-repo-identifier secondary-text', identifier);
  }
}

export function refreshRepositoryDisplays() {
  const collisions = repositoryCollisionNames();
  const entries = new Map(wiState.entries.map(entry => [entryKey(entry), entry]));
  for (const row of byId('entry-list').querySelectorAll('.entry-row')) {
    const entry = entries.get(row.querySelector('.entry-select')?.dataset.key);
    if (entry) renderRepositoryCell(row.querySelector('.target-repo-cell'), entry, collisions);
  }
  renderEffectiveConditions(collisions);
}

function renderEntry(entry, collisions) {
  const item = document.createElement('li');
  item.className = 'entry-row list-row';
  item.dataset.terminal = String(TERMINAL_STATES.has(entry.state));
  item.setAttribute('role', 'row');
  const button = document.createElement('a');
  button.href = entryPageUrl(entry);
  button.className = 'entry-select';
  button.dataset.key = entryKey(entry);
  button.dataset.kind = entry.kind || 'unknown';
  const unanswered = unansweredQuestion(entry);
  button.dataset.unansweredUwi = String(unanswered);
  button.setAttribute('aria-current', String(entryKey(wiState.currentEntry) === entryKey(entry)));

  const title = entryTitle(entry);
  const summary = title === entry.filename ? '' : title;
  const filename = appendCell(item, 'filename-cell');
  button.textContent = entry.filename;
  filename.append(button);
  const status = appendCell(item, 'status-cell');
  const kind = appendTextCell(item, 'entry-kind', KIND_LABELS[entry.kind] || KIND_LABELS.unknown);
  const targetRepo = appendCell(item, 'target-repo-cell');
  renderRepositoryCell(targetRepo, entry, collisions);
  if (entry.target_repo) {
    targetRepo.title = entry.target_repo;
    button.title = entry.target_repo;
    targetRepo.setAttribute('aria-label', `対象リポジトリ: ${entry.target_repo}`);
  }
  const summaryCell = appendCell(item, 'summary-cell text-clip');
  summaryCell.textContent = summary;
  if (summary) summaryCell.title = summary;
  for (const cell of [filename, kind, status, targetRepo, summaryCell]) cell.setAttribute('role', 'cell');
  const badge = document.createElement('span');
  badge.className = 'status-chip state-badge';
  badge.dataset.state = entry.state;
  badge.textContent = entryStateText(entry);
  status.append(badge);
  if (entry.important === true) {
    const important = document.createElement('span');
    important.className = 'status-chip attention-badge important-badge';
    important.textContent = 'important';
    important.dataset.state = 'warning';
    status.append(important);
  }
  if (entry.merge_pending === true) {
    const pending = appendTextCell(status, 'status-chip merge-pending-badge', '取り込み待ち');
    pending.dataset.state = 'warning';
  }
  if (entry.merge_branch) {
    const mergeBranch = document.createElement('span');
    mergeBranch.className = 'status-chip merge-branch-badge';
    mergeBranch.textContent = entry.merge_branch;
    mergeBranch.title = `一時ブランチ: ${entry.merge_branch}`;
    status.append(mergeBranch);
  }

  const waiting = blockedLabel(entry);
  if (waiting) {
    const blocked = appendTextCell(status, 'status-chip blocked-badge', waiting);
    blocked.dataset.state = 'warning';
  }
  if (entry.target_branch) {
    const branch = document.createElement('span');
    branch.className = 'status-chip branch-badge';
    branch.textContent = entry.target_branch;
    branch.title = `系統: ${entry.target_branch}`;
    status.append(branch);
  }
  if (entry.plan) {
    const plan = document.createElement('span');
    plan.className = 'status-chip plan-badge';
    plan.textContent = 'plan';
    status.append(plan);
  }
  if (unanswered) {
    const attention = document.createElement('span');
    attention.className = 'status-chip attention-badge unanswered-badge';
    attention.dataset.state = 'warning';
    attention.textContent = 'unanswered';
    status.append(attention);
  }
  updateEntryStateDisplay(entry, button, badge, summary);
  wiState.entryStateDisplays.set(entryKey(entry), {entry, button, badge, title: summary});
  button.addEventListener('click', event => {
    if (!isPlainPrimaryClick(event) || button.target) return;
    event.preventDefault();
    history.pushState({atkEntry: true}, '', button.href);
    void selectEntry(entry, button);
  });
  // 狭幅の固定列ではリンクの当たり判定がセル内に収まる。行の余白でも同じ項目を開く。  pyfltr: allow-comment
  item.addEventListener('click', event => {
    if (!isPlainPrimaryClick(event) || event.target.closest('a, button') || getSelection()?.toString()) return;
    button.click();
  });
  const copy = document.createElement('button');
  copy.type = 'button';
  copy.className = 'entry-copy button-icon button-text';
  const key = entryKey(entry);
  copy.dataset.key = key;
  copy.dataset.copied = String((copiedLabelDeadlines.get(key) ?? 0) > Date.now());
  copy.title = '要約をコピー';
  const svgNamespace = 'http://www.w3.org/2000/svg';
  const icon = document.createElementNS(svgNamespace, 'svg');
  icon.classList.add('app-icon');
  icon.setAttribute('aria-hidden', 'true');
  for (const [name, id] of [['ready', 'copy'], ['done', 'check']]) {
    const shape = document.createElementNS(svgNamespace, 'use');
    shape.setAttribute(`data-copy-${name}`, '');
    shape.setAttribute('href', `#icon-${id}`);
    icon.append(shape);
  }
  copy.append(icon);
  copy.setAttribute('aria-label', `${entry.filename}の要約をコピー`);
  copy.addEventListener('click', async () => {
    try {
      await (navigator.clipboard.writeText(`${entry.filename} ${entry.summary || ''}`));
      const deadline = Date.now() + COPIED_LABEL_MS;
      copiedLabelDeadlines.set(key, deadline);
      copy.dataset.copied = 'true';
      byId('result-status').textContent = `${entry.filename}をコピーしました。`;
      setTimeout(() => {
        // 同じ項目を再度コピーした場合は、後のクリックの期限で戻す。
        if (copiedLabelDeadlines.get(key) !== deadline) return;
        copiedLabelDeadlines.delete(key);
        const current = document.querySelector(`#entry-list .entry-copy[data-key="${CSS.escape(key)}"]`);
        if (current) current.dataset.copied = 'false';
      }, COPIED_LABEL_MS);
    } catch (error) {
      setGlobalError(diagnostic('WI', 'ブラウザー', `${WI_ROOT} / ${entryKey(entry)}`, `コピーに失敗しました。 ${error.message}`));
    }
  });
  const copyCell = appendCell(item, 'row-copy-cell');
  copyCell.setAttribute('role', 'cell');
  copyCell.append(copy);
  if (summary) decorateWiReferences(summaryCell, {filename: entry.filename});
  return item;
}

const PERIOD_LABELS = {'2w': '直近2週間', '4w': '直近4週間', '8w': '直近8週間'};

function hasNonStateFilters() {
  const query = buildQuery();
  return query.has('q') || query.get('type') !== 'all' || query.get('answered') !== 'all' ||
    query.has('important') || query.has('target_repo') || query.has('target_branch') || query.has('source_kind') ||
    query.has('merge_pending') || query.has('cooldown') || query.has('source');
}

function renderEmptyState() {
  const empty = byId('empty-state');
  const message = byId('empty-state-message');
  const clear = byId('empty-clear-button');
  const allStates = byId('empty-all-states-button');
  const allPeriods = byId('empty-all-periods-button');
  const create = byId('empty-create-button');
  empty.hidden = wiState.entries.length !== 0;
  clear.hidden = true;
  allStates.hidden = true;
  allPeriods.hidden = true;
  create.hidden = true;
  if (wiState.entries.length) return;
  if (wiState.displayMode === 'waiting') {
    message.textContent = '判断待ちの質問はありません。';
    return;
  }
  const query = buildQuery();
  const periodLabel = PERIOD_LABELS[query.get('period')];
  allPeriods.hidden = !periodLabel;
  if (hasNonStateFilters() || !['active', 'all'].includes(query.get('status'))) {
    message.textContent = '条件に一致する項目はありません。';
    clear.hidden = false;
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

// 一覧から除外したファイルの警告を表示する。実際の保存先と次の操作を含む全文は長く、狭い幅では一覧を画面の外へ
// 押し下げるため、警告があることと件数だけを常に示し、全文は折り畳む。
// detailsは作り直さずに中の行だけを差し替え、更新通知による再描画でも開閉状態を保つ。
function renderListWarnings(lines) {
  renderWarnings(byId('list-warning'), lines);
  const summary = byId('list-warning-summary');
  const text = `一覧から除外したファイルの警告: ${lines.length}件`;
  // 外枠は通知領域（role="alert"）のため、同じ件数での再描画で読み上げを繰り返さないよう、変わった時だけ書き換える。
  if (summary.textContent !== text) summary.textContent = text;
  byId('list-warning-box').hidden = lines.length === 0;
}

// 行は項目のクロージャーを持つため、再利用せずに毎回作り直す。
export function renderEntries(warnings = [], announce = false) {
  const list = byId('entry-list');
  const focusedKey = document.activeElement?.classList?.contains('entry-select')
    ? document.activeElement.dataset.key : null;
  wiState.entryStateDisplays.clear();
  const collisions = repositoryCollisionNames();
  renderList(list, wiState.entries, entryKey, entry => renderEntry(entry, collisions));
  refreshCooldownDisplays();
  if (focusedKey) {
    (entryButtonForKey(focusedKey) || list.querySelector('.entry-select') || byId('empty-clear-button')).focus();
  }
  renderPagination();
  renderEffectiveConditions(collisions);
  // 除外したファイルは状態を読めず、状態とファイル名では年月の保存先を特定できないため、応答が持つ実際のパスを対象に示す。
  renderListWarnings(warnings.map(item => diagnostic(
    'WI', SERVE_HOST, item.path || `${WI_ROOT} / ${item.state}/${item.filename}`,
    withNextAction(`一覧から除外したファイル: ${item.reason}`, item.next_action)
  )));
  const emptyClear = byId('empty-clear-button');
  const emptyClearWasFocused = document.activeElement === emptyClear;
  renderEmptyState();
  if (emptyClearWasFocused && emptyClear.hidden) byId('search-input').focus();
  if (announce) {
    byId('result-status').textContent = wiState.entries.length ? `${wiState.entries.length}件を表示` : '一致する項目はありません';
  }
}

export function buildQuery(page = wiState.currentPage) {
  const parameters = new URLSearchParams();
  if (wiState.displayMode === 'waiting') {
    parameters.set('view', 'waiting');
    parameters.set('page', String(page));
    if (byId('waiting-target-filter').value) parameters.set('target_repo', byId('waiting-target-filter').value);
    return parameters;
  }
  if (wiState.displayMode === 'normal') {
    return new URLSearchParams({view: 'normal', type: 'all', status: 'active', answered: 'all', page: String(page)});
  }
  parameters.set('type', byId('kind-filter').value);
  parameters.set('status', byId('state-filter').value);
  parameters.set('answered', byId('answer-filter').value);
  parameters.set('period', byId('period-filter').value);
  if (byId('important-filter').value !== 'all') parameters.set('important', byId('important-filter').value);
  if (byId('merge-pending-filter').value !== 'all') parameters.set('merge_pending', byId('merge-pending-filter').value);
  if (byId('cooldown-filter').value !== 'all') parameters.set('cooldown', byId('cooldown-filter').value);
  const source = byId('source-filter').value;
  const values = {
    target_repo: byId('target-filter').value,
    target_branch: byId('target-branch-filter').value,
    [['set', 'unset'].includes(source) ? 'source_kind' : 'source']: source,
    q: byId('search-input').value.trim()
  };
  Object.entries(values).forEach(([name, value]) => { if (value) parameters.set(name, value); });
  parameters.set('page', String(page));
  return parameters;
}

let copyAllScope;
let copyAllGeneration = 0;
let copyAllSuccessTimer;
let lastCopyAllAnnouncement = '';

function clearCopyAllSuccess() {
  clearTimeout(copyAllSuccessTimer);
  byId('copy-all-button').querySelector('use').setAttribute('href', '#icon-copy');
  byId('copy-all-announcement').textContent = '';
}

export function updateCopyAllScope(query = buildQuery()) {
  const scope = new URLSearchParams(query);
  scope.delete('page');
  const key = scope.toString();
  if (key !== copyAllScope) {
    copyAllScope = key;
    copyAllGeneration += 1;
    clearCopyAllSuccess();
  }
  return copyAllGeneration;
}

function showCopyAllSuccess(count) {
  byId('copy-all-button').querySelector('use').setAttribute('href', '#icon-check');
  const message = `${count}件をコピーしました。`;
  // 同じ件数を続けてコピーしても読み上げに変化を通知する。 pyfltr: allow-comment
  lastCopyAllAnnouncement = message === lastCopyAllAnnouncement ? `${message}\u00a0` : message;
  byId('copy-all-announcement').textContent = lastCopyAllAnnouncement;
  copyAllSuccessTimer = setTimeout(clearCopyAllSuccess, COPIED_LABEL_MS);
}

export async function copyAllEntries() {
  if (wiState.pendingOperations.has('copy-all')) return;
  const query = buildQuery();
  query.delete('page');
  const generation = updateCopyAllScope(query);
  clearCopyAllSuccess();
  setTextMessage('copy-all-status', '');
  try {
    await runPending('copy-all', {
      container: byId('copy-all-button').parentElement, button: byId('copy-all-button')
    }, async () => {
      const payload = await api(`/api/entries?${query.toString()}`);
      const selected = payload.entries;
      if (!selected.length) {
        if (generation === updateCopyAllScope()) {
          setTextMessage('copy-all-status', '現在のフィルターに一致する項目は0件です。条件を変更してください。');
        }
        return;
      }
      await navigator.clipboard.writeText(selected.map(entry => `${entry.filename} ${entry.summary || ''}`).join('\n'));
      if (generation === updateCopyAllScope()) showCopyAllSuccess(selected.length);
    });
  } catch (error) {
    setGlobalError(`全てコピーに失敗しました。 ${error.message} ブラウザーのクリップボード権限と接続を確認し、再度実行してください。`);
  }
}

function renderEffectiveConditions(collisions = repositoryCollisionNames()) {
  const query = buildQuery();
  const selectedRepository = identifier => {
    const name = repositoryName(identifier);
    return collisions.has(name) ? `${name}（${identifier}）` : name;
  };
  const labels = [];
  if (wiState.displayMode === 'search') {
    const state = query.get('status');
    const period = PERIOD_LABELS[query.get('period')];
    if (state !== 'all') labels.push(stateLabel(state));
    if (period) labels.push(period);
  }
  for (const [key, label] of [['q', '検索'], ['type', '種別'], ['answered', '回答'],
    ['important', '重要'], ['target_repo', '対象リポジトリ'], ['target_branch', '系統'], ['source_kind', 'source'], ['source', 'source'],
    ['merge_pending', '取り込み'], ['cooldown', 'cooldown']]) {
    const value = query.get(key);
    if (value && !(value === 'all' && ['type', 'answered'].includes(key))) {
      const option = {type: KIND_LABELS, answered: {yes: '回答済み', no: '未回答'},
        important: {yes: '重要', no: '非重要'}, source_kind: {set: '設定あり', unset: '未設定'},
        merge_pending: {yes: '取り込み待ち', no: '取り込み待ち以外'},
        cooldown: {yes: 'cooldown中', no: 'cooldown中以外'}}[key]?.[value];
      labels.push(`${label}: ${key === 'target_repo' ? selectedRepository(value) : option ?? value}`);
    }
  }
  const status = byId('wi-effective-conditions');
  status.textContent = labels.join('、');
  status.hidden = !labels.length;
  const copy = byId('copy-all-button');
  if (labels.length) copy.setAttribute('aria-describedby', 'wi-effective-conditions');
  else copy.removeAttribute('aria-describedby');
}

export function setDisplayMode(mode) {
  if (wiState.displayMode !== mode) byId('wi-state-counts').hidden = true;
  wiState.displayMode = mode;
  byId('wi-mode-normal').checked = mode === 'normal';
  byId('wi-mode-search').checked = mode === 'search';
  byId('wi-mode-waiting').checked = mode === 'waiting';
  byId('waiting-filters').hidden = mode !== 'waiting';
  byId('wi-filter-options').hidden = mode !== 'search';
  const search = byId('search-input');
  const hint = byId('wi-search-inactive');
  hint.hidden = mode === 'search' || !search.value.trim();
  if (hint.hidden) search.removeAttribute('aria-describedby');
  else search.setAttribute('aria-describedby', hint.id);
  byId('clear-filters-button').hidden = mode !== 'search';
  updateCopyAllScope();
  renderEffectiveConditions();
}
