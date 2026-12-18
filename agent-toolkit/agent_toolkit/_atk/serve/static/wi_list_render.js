// WI一覧の行・状態・条件の描画と検索パラメーター。
import {
  KIND_LABELS, STATE_LABELS, TERMINAL_STATES, byId, entryKey, isPlainPrimaryClick, repositoryName, wiState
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

const DISPLAY_REASONS = {'dependency-unmet-internal': 'blocked', 'dependency-unmet-external': 'blocked', 'when-idle': '他に着手候補あり'};

// UWIの回答待ちも依存の未充足と同じく、ユーザーが一覧で区別する必要はないため`blocked`にまとめる。 pyfltr: allow-comment
function blockedLabel(entry) {
  if (!entry.blocked_reason || entry.blocked_reason === 'cooldown-until') return '';
  if (entry.candidate && entry.blocked_reason === 'dependency-unmet-internal') return '一括着手可';
  return DISPLAY_REASONS[entry.blocked_reason] || entry.blocked_reason;
}

// pyfltr: allow-comment 行のリンクの読み上げは、表示（略称・バッジ）と同じ文字を同じ順で並べる。
function updateEntryStateDisplay(entry, button, badge, title, repository) {
  const state = displayState(entry);
  const label = entryStateText(entry);
  badge.textContent = label;
  badge.dataset.cooldown = String(state === 'cooldown');
  button.setAttribute(
    'aria-label',
    [entry.filename, label, entry.when_idle === true ? '後回し' : '', entry.merge_pending === true ? '取り込み待ち' : '', blockedLabel(entry), entry.target_branch,
      entry.plan ? 'plan' : '', unansweredQuestion(entry) ? 'unanswered' : '',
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

// ラベル列（状態のセル）に出すチップの種類はここだけで決める。 pyfltr: allow-comment
// ユーザーの要件（2026-12-08の発話「この列は幅を狭く保って、余計な情報勝手に足すな」）により、列の幅を狭く保ち、 pyfltr: allow-comment
// ユーザーが求めた情報だけを置く。種類を足す時は、その表示をユーザーが求めたかを確かめ、画面試験の種類の一覧も直す。 pyfltr: allow-comment
export const STATUS_CHIP_KINDS = Object.freeze({
  state: 'state-badge',
  mergePending: 'merge-pending-badge',
  blocked: 'blocked-badge',
  branch: 'branch-badge',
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

// 一覧は再読込のたびに全行を再生成するため、コピー直後の表示は項目の識別子に対応付けて保持する。
const COPIED_LABEL_MS = 2000;
const copiedLabelDeadlines = new Map();

function renderRepositoryCell(cell, entry) {
  const identifier = entry.target_repo_id || entry.target_repo;
  cell.textContent = (wiState.repoNames === null && entry.target_repo_name) || repositoryName(identifier, entry.target_repo);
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
  item.className = 'entry-row list-row';
  item.dataset.terminal = String(TERMINAL_STATES.has(entry.state));
  item.setAttribute('role', 'row');
  if (wiState.detailPendingKeys.has(entryKey(entry))) item.setAttribute('aria-busy', 'true');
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
  renderRepositoryCell(targetRepo, entry);
  if (entry.target_repo) {
    targetRepo.title = entry.target_repo;
    button.title = entry.target_repo;
  }
  const summaryCell = appendCell(item, 'summary-cell text-clip');
  summaryCell.textContent = summary;
  if (summary) summaryCell.title = summary;
  for (const cell of [filename, kind, status, targetRepo, summaryCell]) cell.setAttribute('role', 'cell');
  const badge = appendChip(status, 'state', entryStateText(entry));
  badge.dataset.state = entry.state;
  if (entry.merge_pending === true) appendChip(status, 'mergePending', '取り込み待ち').dataset.state = 'warning';
  const waiting = blockedLabel(entry);
  if (waiting) appendChip(status, 'blocked', waiting).dataset.state = 'warning';
  if (entry.target_branch) appendChip(status, 'branch', entry.target_branch).title = `系統: ${entry.target_branch}`;
  if (entry.when_idle === true) appendChip(status, 'whenIdle', '後回し');
  if (entry.plan) appendChip(status, 'plan', 'plan');
  if (unanswered) appendChip(status, 'unanswered', 'unanswered').dataset.state = 'warning';
  updateEntryStateDisplay(entry, button, badge, summary, targetRepo);
  wiState.entryStateDisplays.set(entryKey(entry), {entry, button, badge, title: summary, repository: targetRepo});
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
    query.has('target_repo') || query.has('target_branch') || query.has('source') ||
    query.has('merge_pending') || query.has('cooldown');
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
    message.textContent = '判断待ちの質問と未確認の報告はありません。';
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
  const idleCount = wiState.entries.filter(entry => entry.when_idle === true).length;
  const firstIdle = wiState.entries.findIndex(entry => entry.when_idle === true);
  const rows = idleCount ? [
    ...wiState.entries.slice(0, firstIdle), {idleHeading: true}, ...wiState.entries.slice(firstIdle)
  ] : wiState.entries;
  renderList(list, rows, row => row.idleHeading ? 'when-idle-heading' : entryKey(row), row => {
    if (!row.idleHeading) return renderEntry(row);
    const heading = document.createElement('div');
    heading.setAttribute('role', 'row');
    const cell = appendCell(heading, 'secondary-text');
    cell.setAttribute('role', 'cell');
    cell.textContent = `後回し（このページ ${idleCount}件）`;
    return heading;
  });
  refreshCooldownDisplays();
  if (focusedKey) {
    (entryButtonForKey(focusedKey) || list.querySelector('.entry-select') || byId('empty-clear-button')).focus();
  }
  renderPagination();
  renderEffectiveConditions();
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
    return parameters;
  }
  if (wiState.displayMode === 'normal') {
    return new URLSearchParams({view: 'normal', type: 'all', status: 'active', answered: 'all', page: String(page)});
  }
  parameters.set('type', byId('kind-filter').value);
  parameters.set('status', byId('state-filter').value);
  parameters.set('answered', byId('answer-filter').value);
  parameters.set('period', byId('period-filter').value);
  if (byId('merge-pending-filter').value !== 'all') parameters.set('merge_pending', byId('merge-pending-filter').value);
  if (byId('cooldown-filter').value !== 'all') parameters.set('cooldown', byId('cooldown-filter').value);
  if (byId('when-idle-filter').value !== 'all') parameters.set('when_idle', byId('when-idle-filter').value);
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

function renderEffectiveConditions() {
  const query = buildQuery();
  const labels = [];
  if (wiState.displayMode === 'search') {
    const state = query.get('status');
    const period = PERIOD_LABELS[query.get('period')];
    if (state !== 'all') labels.push(`state: ${stateLabel(state)}`);
    if (period) labels.push(period);
  }
  // pyfltr: allow-comment 検索語は検索欄に見えているため再掲しない（入力のたびに行が増えて一覧を押し下げない）。
  // pyfltr: allow-comment 条件の名前と値は`atk wi list`のオプション（--type・--answered・--merge-branchなど）と同じ語で示す。
  for (const [key, label] of [['type', 'type'], ['answered', 'answered'],
    ['target_repo', 'target_repo'], ['target_branch', 'target_branch'], ['source', 'source'],
    ['merge_pending', 'merge_branch'], ['cooldown', 'cooldown'], ['when_idle', '後回し']]) {
    const value = query.get(key);
    if (value && !(value === 'all' && ['type', 'answered'].includes(key))) {
      const displayValue = key === 'target_repo' ? byId('target-filter').selectedOptions[0].textContent :
        key === 'when_idle' ? byId('when-idle-filter').selectedOptions[0].textContent : value;
      labels.push(`${label}: ${displayValue}`);
    }
  }
  const status = byId('wi-effective-conditions');
  status.textContent = labels.join('、');
  status.hidden = !labels.length;
  const copy = byId('copy-all-button');
  if (labels.length) copy.setAttribute('aria-describedby', 'wi-effective-conditions');
  else copy.removeAttribute('aria-describedby');
}

// pyfltr: allow-comment 条件の欄はユーザーが条件検索を選んだ時だけ開く。検索欄への入力で条件検索へ移っても開かず、一覧の位置を動かさない。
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
  updateCopyAllScope();
  renderEffectiveConditions();
}
