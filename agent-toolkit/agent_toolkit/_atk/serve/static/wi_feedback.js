import {
  BASE_PATH, SERVE_HOST, WI_ROOT, diagnostic, placeNodes, setBusy, timedFetch
} from "./common.js";
import {
  byId, entryKey, wiState
} from "./wi_state.js";
import {dismissButton, showListFailures} from "./notice.js";
import {focusScreenContent} from "./shell.js";
import {dismissDetailNotice} from "./wi_detail_standing.js";
import {linkWiReferences} from "./wi_reference.js";
import {settleAnswer} from "./write_request.js";

export async function api(path, {timing = {}, ...options} = {}) {
  const route = path.split('?')[0];
  const entryMatch = route.match(/^\/api\/entries\/([^/]+\.md)$/);
  const operation = {
    '/api/entries': options.method ? '項目登録' : '一覧取得',
    '/api/repos': '対象リポジトリ一覧取得',
    '/api/branches': 'ブランチの登録取得',
    '/api/sync': 'Git同期',
    '/api/entries/batch': '一括登録',
    '/api/entries/answer': '回答保存',
    '/api/entries/user-comment': 'ユーザーコメント保存',
    '/api/entries/remove': '削除',
    '/api/entries/adopt': '採用',
    '/api/entries/reject': '却下',
    '/api/entries/hold': '保留',
    '/api/entries/unhold': '保留解除',
    '/api/entries/return-to-inbox': 'inboxへ戻す'
  }[route] || '詳細取得・保存';
  const target = entryMatch ? entryMatch.slice(1).map(decodeURIComponent).join('/') : operation;
  // 変更通知の読み直しだけを分けると、後から始めた読み取りが古い応答で上書きする。 pyfltr: allow-comment(判断の理由)
  const request = {
    ...options,
    ...(options.method ? {} : {fresh: true}),
    headers: {'Content-Type': 'application/json', ...(options.headers || {})}
  };
  try {
    const {state, status, payload, reason, error} = await settleAnswer(timedFetch('wi', BASE_PATH + path, {...(options.method ? {onResend: timing.onResend, answer: timing.answer} : {}), ...request}, timing));
    if (error) throw error;
    if (state !== 'done') {
      throw Object.assign(new Error(reason), {status, payload, outcomeUnknown: Boolean(options.method) && state === 'unknown'});
    }
    if (options.method && (route === '/api/sync' || route.startsWith('/api/entries'))) wiState.keptLists = new Map();
    return payload;
  } catch (error) {
    error.wiReason = error.status === undefined && !error.cause && error.name !== 'AbortError'
      ? `${SERVE_HOST}から応答がありませんでした。` : error.message;
    error.message = diagnostic('WI', SERVE_HOST, `${WI_ROOT} / ${target}`, error.wiReason);
    throw error;
  }
}

export function detailFailureMessage(error, prefix = '', recovery = '') {
  const message = `${prefix}${error.wiReason ?? error.message}${recovery}`;
  return error.wiReason === undefined ? message : `${message} ${diagnostic('WI', SERVE_HOST, WI_ROOT, '')}`;
}

export function reportFailure(message, {
  key = message, filenames = [], inputMode = '', result = null, place = 'near', target = openDetailTarget(place),
  pageMessage = message.includes(target) ? message : `${target}: ${message}`, lasting = false, pressed = false
} = {}) {
  const dialog = place === 'page' ? '' : noticeDialogName();
  const failure = {
    key, target, message, pageMessage, filenames, inputMode, result, lasting, dialog, page: place !== 'near' || !dialog,
    // 押した操作の失敗は、ほかの画面へ移った後に届いても、そこで読めるようにする。 pyfltr: allow-comment(判断の理由)
    away: pressed && document.body.dataset.screen !== 'wi',
    pageFilenames: filenames.length || !target ? filenames : [target]
  };
  wiState.operationFailures = [failure, ...wiState.operationFailures.filter(item => item.key !== key)]
    .sort((first, second) => second.lasting - first.lasting);
  renderFailures();
}

export function restateFailure(failure, message, page = message.includes(failure.target) ? message : `${failure.target}: ${message}`) {
  Object.assign(failure, {message, pageMessage: page});
  renderFailures();
}

const openDetailTarget = place => place !== 'page' && ['detail', 'delete'].includes(noticeDialogName())
  ? entryKey(wiState.currentEntry) : '';

const concernsOpenDetail = failure => !failure.target || failure.target === entryKey(wiState.currentEntry);

export function dropFailures(matches) {
  const remaining = wiState.operationFailures.filter(failure => !matches(failure));
  if (remaining.length === wiState.operationFailures.length) return;
  wiState.operationFailures = remaining;
  renderFailures();
}

export function resolveFailure(key) {
  dropFailures(failure => failure.key === key);
}

function releaseDialogFailures(name, read) {
  const next = noticeDialogName();
  dropFailures(failure => failure.dialog === name && !failure.message);
  // 削除できたか分からないことは、確認を閉じた後も詳細に残す。 pyfltr: allow-comment(判断の理由)
  if (read) dropFailures(failure => failure.dialog === name && !failure.page && !(next && failure.result?.kind === 'lost') && concernsOpenDetail(failure));
  for (const failure of wiState.operationFailures.filter(item => item.dialog === name)) {
    failure.dialog = next;
    failure.page ||= !next;
  }
  renderFailures();
}

document.addEventListener('atk-screen-change', ({detail}) => {
  if (detail !== 'wi') return;
  for (const failure of wiState.operationFailures) failure.away = false;
  renderFailures();
});

const DIALOG_ALERTS = ['detail', 'create', 'delete'];

function clearDialogStatus(name) {
  if (name !== 'create') setTextMessage(`${name}-status`, '');
}

function noticeDialogName() {
  const name = topmostDialog()?.id.replace(/-dialog$/, '') ?? '';
  return DIALOG_ALERTS.includes(name) ? name : '';
}

function renderFailures() {
  showListFailures(wiState.operationFailures.filter(failure => failure.page && failure.message).map(failure => ({
    owner: failure, away: failure.away, message: failure.pageMessage, filenames: failure.pageFilenames,
    close: () => dropFailures(shown => shown === failure)
  })));
  DIALOG_ALERTS.forEach(name => renderDialogMessages(`${name}-alert`));
}

const messageNodes = new WeakMap();

function messageNode(owner, message, filenames) {
  const shown = messageNodes.get(owner);
  if (shown?.message === message) return shown.node;
  const node = document.createElement('span');
  node.className = 'ui-notice-text';
  setOperationReferenceText(node, message, filenames);
  messageNodes.set(owner, {message, node});
  return node;
}

export function setTextMessage(id, message, {filenames = [], tone = 'success', judged = false} = {}) {
  if (message) wiState.dialogMessages.set(id, {message, filenames, tone, judged});
  else wiState.dialogMessages.delete(id);
  renderDialogMessages(id);
}

export function renderDialogMessages(id) {
  const element = byId(id);
  const name = id.replace(/-(alert|status)$/, '');
  const nodes = !id.endsWith('-alert') ? [] : wiState.operationFailures.filter(failure => failure.dialog === name && failure.message)
    .map(failure => !concernsOpenDetail(failure)
      ? messageNode(failure, failure.pageMessage, failure.pageFilenames)
      : messageNode(failure, failure.message, failure.filenames));
  const text = wiState.dialogMessages.get(id);
  if (text) nodes.push(messageNode(text, text.message, text.filenames));
  if (text && id.endsWith('-status')) element.dataset.tone = text.tone;
  element.hidden = !nodes.length;
  if (!nodes.length) {
    element.replaceChildren();
    return;
  }
  const arrived = nodes.some(node => !element.contains(node));
  placeNodes(element, [element.querySelector('.ui-notice-dismiss') ?? dismissButton('ui-notice-dismiss', () => closeDialogNotice(id, name)), ...nodes]);
  if (arrived && name === 'detail') {
    foldMoreForNotice(element);
    if (byId('user-comment-panel').contains(document.activeElement)) revealActions(document.activeElement);
  }
}

function closeDialogNotice(id, name) {
  setTextMessage(id, '');
  dropFailures(failure => failure.dialog === name && (id.endsWith('-alert') || !failure.message));
  if (name === 'detail') dismissDetailNotice();
}

export function clearDetailInputFailure(mode) {
  wiState.detailNews.updated = false;
  dropFailures(failure => failure.dialog === 'detail' && failure.inputMode === mode && concernsOpenDetail(failure));
}

function setOperationReferenceText(element, message, filenames) {
  element.textContent = message;
  const names = filenames.filter(name => typeof name === 'string' && name.endsWith('.md'));
  if (names.length) linkWiReferences(element, {referenced_wi_names: [...new Set(names)]}, {allowUnlistedDated: false});
}

export function setGlobalError(message, key = message, {located = false, pressed = false} = {}) {
  reportFailure(located ? message : withLocation(message), {key, place: 'page', pressed});
}

export function showCopyFailure(message) {
  if (message) reportFailure(message, {key: 'copy'});
  else resolveFailure('copy');
}

function withLocation(message) {
  return message.includes('［WI / ') ? message : diagnostic('WI', SERVE_HOST, `${WI_ROOT} / 操作`, message);
}

export function clearDialogMessages(dialogName) {
  if (dialogName === 'detail') {
    byId('detail-announcement').textContent = '';
    wiState.detailNews = {};
  }
  setTextMessage(`${dialogName}-alert`, '');
  clearDialogStatus(dialogName);
}

function topmostDialog() {
  for (let index = wiState.dialogStack.length - 1; index >= 0; index -= 1) {
    const dialog = byId(wiState.dialogStack[index]);
    if (dialog && dialog.open) return dialog;
  }
  return null;
}

export function deliverOperationFailure(error, {
  prefix = '', unanswered = '', ...failure
} = {}) {
  if (unanswered && error.status === undefined && error.wiReason !== undefined) {
    deliverFailureMessage(unanswered, failure);
    return;
  }
  if (error.outcomeUnknown || error.payload?.code === 'git_interrupted') prefix = '';
  deliverFailureMessage(noticeDialogName() ? detailFailureMessage(error, prefix) : `${prefix}${error.message}`, failure);
}

export function deliverFailureMessage(message, details = {}) {
  const dialog = noticeDialogName();
  if (dialog && !wiState.dialogMessages.get(`${dialog}-status`)?.judged) clearDialogStatus(dialog);
  reportFailure(dialog ? message : withLocation(message), {pressed: true, ...details});
  if (dialog) revealAlert(byId(`${dialog}-alert`));
}

export function openDialog(dialog, origin, focusTarget) {
  wiState.dialogOrigins.set(dialog.id, origin || document.activeElement);
  const previous = wiState.dialogStack.indexOf(dialog.id);
  if (previous >= 0) wiState.dialogStack.splice(previous, 1);
  wiState.dialogStack.push(dialog.id);
  dialog.showModal();
  if (focusTarget) focusTarget.focus();
}

export function openDetailDialog(origin) {
  const body = byId('detail-dialog-body');
  openDialog(byId('detail-dialog'), origin, body);
  body.scrollTop = 0;
}

export function closeDialog(dialog, {restoreFocus = true, read = false} = {}) {
  const wasOpen = dialog.open;
  if (wasOpen) dialog.close();
  const index = wiState.dialogStack.lastIndexOf(dialog.id);
  if (index >= 0) wiState.dialogStack.splice(index, 1);
  releaseDialogFailures(dialog.id.replace(/-dialog$/, ''), read);
  const origin = wiState.dialogOrigins.get(dialog.id);
  wiState.dialogOrigins.delete(dialog.id);
  if (!wasOpen || !restoreFocus || !origin) return;
  if (origin.checkVisibility()) origin.focus();
  else if (document.body.dataset.screen === 'wi') byId('search-input').focus();
  else focusScreenContent(document.body.dataset.screen);
}

export function focusBelowAlert(input, alert) {
  if (input.disabled) return;
  input.focus();
  revealBelowAlert(input, alert);
}

export function focusWithActions(input) {
  input.focus();
  revealActions(input);
}

export function revealActions(input) {
  input.closest('section').scrollIntoView({block: 'nearest', behavior: 'instant'});
}

// 低い画面ではダイアログ全体をスクロールする（`app_ui.css`）。 pyfltr: allow-comment(連動先)
export function scrollAreaOf(element) {
  const body = element.closest('.dialog-body');
  return body && getComputedStyle(body).overflowY === 'visible' ? body.closest('dialog') : body;
}

// 通知は本文の中でだけ上端に留まるため、下の操作の段まで送っていると、通知も画面の外に出ている。 pyfltr: allow-comment(判断の理由)
export function revealAlert(alert) {
  const area = scrollAreaOf(alert);
  if (area && !alert.hidden) area.scrollTop -= Math.max(0, area.getBoundingClientRect().top - alert.getBoundingClientRect().top);
}

// 低い画面では、開いた「その他の操作」が本文を狭め、知らせが読めない。 pyfltr: allow-comment(判断の理由)
function foldMoreForNotice(notice) {
  const more = byId('detail-more');
  if (!more.open || notice.scrollHeight <= notice.clientHeight + 1) return;
  const focused = more.contains(document.activeElement);
  more.open = false;
  if (focused) more.querySelector('summary').focus({preventScroll: true});
}

function revealBelowAlert(input, alert) {
  const area = scrollAreaOf(input);
  if (!area || alert.hidden) return;
  const gap = parseFloat(getComputedStyle(input.closest('.dialog-body')).rowGap);
  const covered = alert.getBoundingClientRect().bottom + gap - input.getBoundingClientRect().top;
  if (covered > 0) area.scrollTop -= covered;
}

byId('detail-dialog-body').addEventListener('focusin', ({target}) => {
  const alert = byId('detail-alert');
  if (alert.dataset.pinned === 'compact' && !alert.contains(target) && target !== byId('detail-dialog-body')) {
    revealBelowAlert(target, alert);
  }
});

export function setFieldError(input, errorElement, message) {
  input.setAttribute('aria-invalid', message ? 'true' : 'false');
  errorElement.textContent = message;
  errorElement.hidden = !message;
}

export function firstInvalid(inputs) {
  const invalid = inputs.find(input => input.getAttribute('aria-invalid') === 'true');
  if (invalid) {
    invalid.focus();
    const error = (invalid.getAttribute('aria-describedby') || '').split(/\s+/)
      .map(byId).find(element => element && !element.hidden);
    if (error) error.scrollIntoView({block: 'center', behavior: 'instant'});
  }
  return invalid;
}

export async function runPending(key, {container, button}, operation) {
  if (wiState.pendingOperations.has(key)) return undefined;
  wiState.pendingOperations.add(key);
  const controls = Array.from(container.querySelectorAll('input, select, textarea, button'))
    .filter(control => control !== button && !control.classList.contains('dialog-close'));
  const previous = controls.map(control => control.disabled);
  controls.forEach(control => { control.disabled = true; });
  const ignorePress = event => {
    event.preventDefault();
    event.stopImmediatePropagation();
  };
  button.addEventListener('click', ignorePress, true);
  setBusy(button, true);
  container.setAttribute('aria-busy', 'true');
  const restorePendingState = () => {
    controls.forEach((control, index) => { control.disabled = previous[index]; });
    button.removeEventListener('click', ignorePress, true);
    setBusy(button, false);
    container.setAttribute('aria-busy', 'false');
    wiState.pendingOperations.delete(key);
  };
  try {
    return await Promise.resolve().then(operation);
  } finally {
    restorePendingState();
  }
}
