import {
  BASE_PATH, SERVE_HOST, WI_ROOT, diagnostic, placeNodes, setBusy, timedFetch
} from "./common.js";
import {
  byId, entryKey, wiState
} from "./wi_state.js";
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
  key = message, filenames = [], inputMode = '', refusal = null, place = 'near', target = openDetailTarget(place),
  pageMessage = message.includes(target) ? message : `${target}: ${message}`, staleMessage = message, lasting = false, unanswered = false
} = {}) {
  const dialog = place === 'page' ? '' : noticeDialogName();
  const failure = {
    key, target, message, pageMessage, staleMessage, filenames, inputMode, refusal, lasting, unanswered, dialog, page: place !== 'near' || !dialog,
    pageFilenames: filenames.length || !target ? filenames : [target]
  };
  wiState.operationFailures = [failure, ...wiState.operationFailures.filter(item => item.key !== key)]
    .sort((first, second) => second.lasting - first.lasting);
  if (failure.page) rememberNoticeOrigin(true);
  renderFailures();
}

export function restateFailure(failure, message) {
  Object.assign(failure, {message, pageMessage: message.includes(failure.target) ? message : `${failure.target}: ${message}`, staleMessage: message});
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
  if (read) dropFailures(failure => failure.dialog === name && !failure.page && !(next && failure.unanswered) && concernsOpenDetail(failure));
  for (const failure of wiState.operationFailures.filter(item => item.dialog === name)) {
    failure.dialog = next;
    failure.page ||= !next;
  }
  renderFailures();
}

const DIALOG_ALERTS = ['detail', 'create', 'delete'];

function noticeDialogName() {
  const name = topmostDialog()?.id.replace(/-dialog$/, '') ?? '';
  return DIALOG_ALERTS.includes(name) ? name : '';
}

function renderFailures() {
  renderOperationNotice();
  DIALOG_ALERTS.forEach(name => renderDialogMessages(`${name}-alert`));
}

const messageNodes = new WeakMap();

function messageNode(owner, region, className, message, filenames = []) {
  const nodes = messageNodes.get(owner) ?? {};
  messageNodes.set(owner, nodes);
  if (nodes[region]?.message !== message) {
    const node = document.createElement('span');
    node.className = className;
    setOperationReferenceText(node, message, filenames);
    nodes[region] = {message, node};
  }
  return nodes[region].node;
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
      ? messageNode(failure, id, 'ui-notice-text', failure.pageMessage, failure.pageFilenames)
      : messageNode(failure, id, 'ui-notice-text',
        wiState.detailRefreshRequired ? failure.staleMessage : failure.message, failure.filenames));
  const text = wiState.dialogMessages.get(id);
  if (text) nodes.push(messageNode(text, id, 'ui-notice-text', text.message, text.filenames));
  if (text && id.endsWith('-status')) element.dataset.tone = text.tone;
  element.hidden = !nodes.length;
  if (!nodes.length) {
    element.replaceChildren();
    return;
  }
  const arrived = nodes.some(node => !element.contains(node));
  placeNodes(element, [element.querySelector('.ui-notice-dismiss') ?? dismissButton(id, name), ...nodes]);
  if (arrived && name === 'detail') foldMoreForNotice(element);
}

function dismissButton(id, name) {
  const element = byId(id);
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'ui-notice-dismiss';
  close.setAttribute('aria-label', '操作通知を閉じる');
  close.innerHTML = '<svg class="app-icon" aria-hidden="true"><use href="#icon-x"></use></svg>';
  const dialog = element.closest?.('dialog');
  const inside = node => Boolean(node && node !== document.body && typeof node.focus === 'function' &&
    dialog?.contains?.(node) && !element.contains?.(node));
  const origin = inside(document.activeElement) ? document.activeElement : null;
  let previous = null;
  close.addEventListener('focus', event => { previous = inside(event.relatedTarget) ? event.relatedTarget : null; });
  close.addEventListener('click', () => {
    if (name === 'detail') wiState.detailNews = {};
    setTextMessage(id, '');
    dropFailures(failure => failure.dialog === name && (id.endsWith('-alert') || !failure.message));
    const usable = node => node?.isConnected && !node.closest?.('[hidden]') && !node.disabled && node.getClientRects?.().length;
    const target = [previous, origin].find(usable);
    if (target) target.focus({preventScroll: true});
    else element.closest('.dialog-body').focus({preventScroll: true});
  });
  return close;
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

export function setGlobalError(message, key = message, {located = false} = {}) {
  wiState.refreshFocusRequested = false;
  if (message) reportFailure(located ? message : withLocation(message), {key, place: 'page'});
  else closeOperationNotice();
}

export function showCopyFailure(message) {
  if (message) reportFailure(message, {key: 'copy'});
  else resolveFailure('copy');
}

function withLocation(message) {
  return message.includes('［WI / ') ? message : diagnostic('WI', SERVE_HOST, `${WI_ROOT} / 操作`, message);
}

function focusRefreshButton() {
  const refreshButton = byId('refresh-button');
  if (refreshButton.disabled) {
    wiState.refreshFocusRequested = true;
    return;
  }
  wiState.refreshFocusRequested = false;
  refreshButton.focus();
}

function restoreRefreshFocus() {
  if (!wiState.refreshFocusRequested) return;
  const refreshButton = byId('refresh-button');
  if (refreshButton.disabled) return;
  wiState.refreshFocusRequested = false;
  refreshButton.focus();
}

export function clearDialogMessages(dialogName) {
  if (dialogName === 'detail') {
    byId('detail-announcement').textContent = '';
    wiState.detailNews = {};
  }
  setTextMessage(`${dialogName}-alert`, '');
  setTextMessage(`${dialogName}-status`, '');
}

export function showToast(message, filenames = []) {
  clearTimeout(wiState.noticeTimer);
  rememberNoticeOrigin(false);
  const result = {message, filenames};
  wiState.operationResult = result;
  renderOperationNotice();
  if (!byId('operation-notice-message').querySelector('.ui-toast-result a')) {
    wiState.noticeTimer = setTimeout(() => {
      wiState.operationResult = null;
      renderOperationNotice();
    }, 6000);
  }
}

function rememberNoticeOrigin(isError) {
  wiState.noticeOrigin = isError && wiState.pendingOperations.has('sync') ? byId('refresh-button') :
    (document.activeElement === document.body ? wiState.lastFocusedElement : document.activeElement);
}

const failureCounts = new Map();

function renderOperationNotice() {
  const notice = byId('operation-notice');
  const output = byId('operation-notice-message');
  const failures = wiState.operationFailures.filter(failure => failure.page && failure.message);
  const result = wiState.operationResult;
  if (!failures.length && !result) {
    if (!notice.hidden && !('vacated' in notice.dataset)) notice.hidden = true;
    return;
  }
  const nodes = failures.map(failure => messageNode(failure, 'page', 'ui-toast-item', failure.pageMessage, failure.pageFilenames));
  if (failures.length > 1) {
    const count = `失敗が${failures.length}件あります。`;
    if (!failureCounts.has(count)) failureCounts.set(count, {});
    nodes.unshift(messageNode(failureCounts.get(count), 'page', 'ui-toast-item', count));
  }
  if (result) nodes.unshift(messageNode(result, 'page', 'ui-toast-item ui-toast-result', result.message, result.filenames));
  const first = output.firstChild;
  placeNodes(output, nodes);
  if (first !== nodes[0]) output.scrollTop = 0;
  const isError = failures.length > 0;
  notice.dataset.error = String(isError);
  if (isError) notice.dataset.tone = 'error';
  else delete notice.dataset.tone;
  notice.setAttribute('role', isError ? 'alert' : 'status');
  delete notice.dataset.vacated;
  notice.inert = false;
  notice.removeAttribute('aria-hidden');
  notice.hidden = false;
}

export function closeOperationNotice() {
  clearTimeout(wiState.noticeTimer);
  wiState.operationResult = null;
  dropFailures(failure => failure.page);
  byId('operation-notice').hidden = true;
  const returnTarget = wiState.noticeOrigin?.isConnected && !wiState.noticeOrigin.disabled ? wiState.noticeOrigin : byId('refresh-button');
  if (returnTarget === byId('refresh-button')) focusRefreshButton();
  else returnTarget.focus();
  wiState.noticeOrigin = null;
}

export function keepOperationNoticeSpace() {
  const notice = byId('operation-notice');
  const scrollArea = notice.closest('.wi-screen-scroll');
  const main = scrollArea?.querySelector(':scope > main');
  if (!main) return;
  // 消す瞬間に測るとレイアウトが確定してスクロール位置が戻されるため、表示中の状態で先に測っておく。
  // pyfltr: allow-comment(外部制約)
  let overlapsEnd = false;
  const measure = () => {
    overlapsEnd = !notice.hidden && scrollArea.scrollTop + scrollArea.clientHeight >
      main.getBoundingClientRect().bottom - scrollArea.getBoundingClientRect().top + scrollArea.scrollTop + 1;
  };
  const release = () => {
    delete notice.dataset.vacated;
    notice.inert = false;
    notice.removeAttribute('aria-hidden');
  };
  new MutationObserver(() => {
    if (!notice.hidden) return measure();
    if ('vacated' in notice.dataset || !overlapsEnd) return release();
    notice.dataset.vacated = '';
    notice.inert = true;
    notice.setAttribute('aria-hidden', 'true');
    notice.hidden = false;
  }).observe(notice, {attributes: true, attributeFilter: ['hidden']});
  new ResizeObserver(measure).observe(scrollArea);
  new ResizeObserver(measure).observe(main);
  scrollArea.addEventListener('scroll', () => {
    measure();
    if ('vacated' in notice.dataset && !overlapsEnd) notice.hidden = true;
  }, {passive: true});
}

function topmostDialog() {
  for (let index = wiState.dialogStack.length - 1; index >= 0; index -= 1) {
    const dialog = byId(wiState.dialogStack[index]);
    if (dialog && dialog.open) return dialog;
  }
  return null;
}

export function deliverOperationFailure(error, {
  prefix = '', recovery = '', staleRecovery = recovery, unanswered = '', ...failure
} = {}) {
  if (unanswered && error.status === undefined && error.wiReason !== undefined) {
    deliverOperationMessage(unanswered, true, [], {...failure, unanswered: true});
    return;
  }
  if (error.outcomeUnknown || error.payload?.code === 'git_interrupted') prefix = '';
  const text = added => noticeDialogName()
    ? detailFailureMessage(error, prefix, added)
    : `${prefix}${error.message}${added}`;
  deliverOperationMessage(text(recovery), true, [], {staleMessage: text(staleRecovery), ...failure});
}

export function deliverOperationMessage(message, isError = false, filenames = [], failure = {}) {
  const dialog = noticeDialogName();
  // モーダルはtop layerへ描画されるため、ページに固定した通知は`::backdrop`の下に隠れ、暗く表示されて操作も受け
  // 付けない。 pyfltr: allow-comment(外部制約)
  if (isError) {
    if (dialog && !wiState.dialogMessages.get(`${dialog}-status`)?.judged) setTextMessage(`${dialog}-status`, '');
    reportFailure(dialog ? message : withLocation(message), {filenames, ...failure});
    if (dialog) revealAlert(byId(`${dialog}-alert`));
  } else if (dialog) {
    if (dialog !== 'detail') setTextMessage(`${dialog}-alert`, '');
    setTextMessage(`${dialog}-status`, message, {filenames});
  } else showToast(message, filenames);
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
  if (wasOpen && restoreFocus && origin && typeof origin.focus === 'function') origin.focus();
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
function scrollAreaOf(element) {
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
    restoreRefreshFocus();
  }
}
