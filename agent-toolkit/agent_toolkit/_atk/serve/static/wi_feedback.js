// WI画面のAPI呼出し・通知・ダイアログと送信中表示。
import {
  BASE_PATH, SERVE_HOST, WI_ROOT, diagnostic, interruptedByShutdown, requireAnswer, setBusy, timedFetch
} from "./common.js";
import {
  byId, entryKey, wiState
} from "./wi_state.js";
import {linkWiReferences} from "./wi_reference.js";

// 理由の後へ次の操作を続ける。APIの応答と一覧の警告は理由と次の操作を別項目で持つため、表示の直前に合わせる。
export function withNextAction(reason, nextAction) {
  if (typeof nextAction !== 'string' || !nextAction.trim()) return reason;
  return `${reason.replace(/[。.]$/, '')}。次の操作: ${nextAction}`;
}

export async function api(path, {timing = {}, ...options} = {}) {
  const route = path.split('?')[0];
  const entryMatch = route.match(/^\/api\/entries\/([^/]+\.md)$/);
  const operation = {
    '/api/entries': options.method ? '項目登録' : '一覧取得',
    '/api/repos': '対象リポジトリ一覧取得',
    '/api/branches': '系統の登録取得',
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
  // 進行中の読み取りの応答には、始めた後の変更が入っていないことがあるため、相乗りせずに読み直す。 pyfltr: allow-comment
  // 変更通知の読み直しだけを分けると、後から始めた読み取りが古い応答で上書きする。 pyfltr: allow-comment
  const request = {
    ...options,
    ...(options.method ? {} : {fresh: true}),
    headers: {'Content-Type': 'application/json', ...(options.headers || {})}
  };
  try {
    const response = requireAnswer(await timedFetch('wi', BASE_PATH + path, request, timing));
    const payload = await (response.ok ? response.json() : response.json().catch(() => ({})));
    if (!response.ok) {
      // 次の操作をmessageへ含め、同期・一括登録など各操作の失敗通知がそのまま表示できるようにする。
      const error = new Error(
        withNextAction(payload.error || `サーバーが処理できませんでした（HTTP ${response.status}）。`, payload.next_action)
      );
      error.status = response.status;
      error.payload = payload;
      error.outcomeUnknown = Boolean(options.method) && interruptedByShutdown(payload);
      throw error;
    }
    // 変更の前に取った一覧を、次の切り替えで見せない。途中の取得は前のMapへ書くため、後から届いても混ざらない。 pyfltr: allow-comment
    if (options.method) wiState.keptLists = new Map();
    return payload;
  } catch (error) {
    // プロキシが返した応答は、届かなかった時と同じ文にする。`fetch`と本文の読み取りの失敗は、共通の処理が読める文にしている。 pyfltr: allow-comment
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

// 失敗は、読まれるか解消するまで消さない。消すのは次の時だけで、ほかの結果や自動の読み直しでは消さない。 pyfltr: allow-comment
// 通知を閉じた時、通知を出したダイアログをユーザーが閉じた時、同じ操作をやり直した時と、保存済みと分かった時。 pyfltr: allow-comment
// 結果を受けて画面がダイアログを閉じた時は、失敗を操作通知へ移す（`closeDialog`）。 pyfltr: allow-comment
// key: 操作と対象。同じ`key`の失敗は新しい方だけを残す。省くと文そのもの。 pyfltr: allow-comment
// target: 失敗した項目のファイル名。省くと開いている詳細の項目で、項目に結び付かない失敗は空にする。 pyfltr: allow-comment
// place: `near`は開いているダイアログの中（なければ操作通知）、`page`は操作通知、`both`は両方。 pyfltr: allow-comment
// pageMessage: 対象の詳細の外で出す時の文。省くと、対象の名前がない文には名前を添える。 pyfltr: allow-comment
// staleMessage: 開いている詳細が最新でない間だけ替わりに出す文。 pyfltr: allow-comment
// lasting: 操作の結果ではなく続いている状態。後から出た操作の長い失敗に隠れないよう、先頭に出す。 pyfltr: allow-comment
export function reportFailure(message, {
  key = message, filenames = [], inputMode = '', place = 'near', target = openDetailTarget(place),
  pageMessage = message.includes(target) ? message : `${target}: ${message}`, staleMessage = message, lasting = false
} = {}) {
  const dialog = place === 'page' ? '' : noticeDialogName();
  const failure = {
    key, target, message, pageMessage, staleMessage, filenames, inputMode, lasting, dialog, page: place !== 'near' || !dialog,
    pageFilenames: filenames.length || !target ? filenames : [target]
  };
  wiState.operationFailures = [failure, ...wiState.operationFailures.filter(item => item.key !== key)]
    .sort((first, second) => second.lasting - first.lasting);
  if (failure.page) rememberNoticeOrigin(true);
  renderFailures();
}

const openDetailTarget = place => place !== 'page' && ['detail', 'delete'].includes(noticeDialogName())
  ? entryKey(wiState.currentEntry) : '';

// 開いている詳細の項目の失敗か、項目に結び付かない失敗かを返す。 pyfltr: allow-comment
const concernsOpenDetail = failure => !failure.target || failure.target === entryKey(wiState.currentEntry);

// 解消したか、ユーザーが読んだ失敗を消す。 pyfltr: allow-comment
export function dropFailures(matches) {
  const remaining = wiState.operationFailures.filter(failure => !matches(failure));
  if (remaining.length === wiState.operationFailures.length) return;
  wiState.operationFailures = remaining;
  renderFailures();
}

export function resolveFailure(key) {
  dropFailures(failure => failure.key === key);
}

// 閉じたダイアログの失敗を、下のダイアログか操作通知へ移す。 pyfltr: allow-comment
// `read`は、ユーザーが読んで閉じた時。ほかの項目の失敗は、その項目の操作に戻れるように残す。 pyfltr: allow-comment
function releaseDialogFailures(name, read) {
  const next = noticeDialogName();
  if (read) dropFailures(failure => failure.dialog === name && !failure.page && concernsOpenDetail(failure));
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

// 同じ文の要素は使い回し、読み上げとスクロール位置を保つ。 pyfltr: allow-comment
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

function arrangeNodes(container, nodes) {
  for (const child of [...container.children]) {
    if (!nodes.includes(child)) child.remove();
  }
  nodes.forEach((node, index) => {
    if (container.children[index] !== node) container.insertBefore(node, container.children[index] ?? null);
  });
}

// ダイアログの結果表示の領域へ、失敗ではない文（いまの状態の案内や成功）を1件出す。空文字列で消す。 pyfltr: allow-comment
export function setTextMessage(id, message, {inputMode = '', filenames = []} = {}) {
  if (message) wiState.dialogMessages.set(id, {message, inputMode, filenames});
  else wiState.dialogMessages.delete(id);
  renderDialogMessages(id);
}

export function renderDialogMessages(id) {
  const element = byId(id);
  const name = id.replace(/-(alert|status)$/, '');
  const nodes = !id.endsWith('-alert') ? [] : wiState.operationFailures.filter(failure => failure.dialog === name)
    .map(failure => !concernsOpenDetail(failure)
      ? messageNode(failure, id, 'ui-notice-text', failure.pageMessage, failure.pageFilenames)
      : messageNode(failure, id, 'ui-notice-text',
        wiState.detailRefreshRequired ? failure.staleMessage : failure.message, failure.filenames));
  const text = wiState.dialogMessages.get(id);
  if (text) nodes.push(messageNode(text, id, 'ui-notice-text', text.message, text.filenames));
  element.hidden = !nodes.length;
  if (!nodes.length) {
    element.replaceChildren();
    return;
  }
  // 閉じる操作を先に置き、通知の右上へ回り込ませる。文は閉じる操作の下で枠の幅いっぱいに折り返す。 pyfltr: allow-comment
  arrangeNodes(element, [element.querySelector('.ui-notice-dismiss') ?? dismissButton(id, name), ...nodes]);
}

function dismissButton(id, name) {
  const element = byId(id);
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'ui-notice-dismiss';
  close.setAttribute('aria-label', '操作通知を閉じる');
  close.innerHTML = '<svg class="app-icon" aria-hidden="true"><use href="#icon-x"></use></svg>';
  // 閉じた後は、閉じる操作へ移る前に操作していた要素（入力欄や保存ボタン）へ戻す。 pyfltr: allow-comment
  // 戻せない時は通知を出した時点の操作へ、それも無い時だけ本文の領域へ置く。 pyfltr: allow-comment
  const dialog = element.closest?.('dialog');
  const inside = node => Boolean(node && node !== document.body && typeof node.focus === 'function' &&
    dialog?.contains?.(node) && !element.contains?.(node));
  const origin = inside(document.activeElement) ? document.activeElement : null;
  let previous = null;
  close.addEventListener('focus', event => { previous = inside(event.relatedTarget) ? event.relatedTarget : null; });
  close.addEventListener('click', () => {
    setTextMessage(id, '');
    if (id.endsWith('-alert')) dropFailures(failure => failure.dialog === name);
    const usable = node => node?.isConnected && !node.closest?.('[hidden]') && !node.disabled && node.getClientRects?.().length;
    const target = [previous, origin].find(usable);
    if (target) target.focus({preventScroll: true});
    else element.closest('.dialog-body').focus({preventScroll: true});
  });
  return close;
}

// 入力をやめるか最新の内容から始め直した時に、その入力の失敗と案内を消す。 pyfltr: allow-comment
export function clearDetailInputFailure(mode) {
  if (wiState.dialogMessages.get('detail-alert')?.inputMode === mode) setTextMessage('detail-alert', '');
  dropFailures(failure => failure.dialog === 'detail' && failure.inputMode === mode && concernsOpenDetail(failure));
}

function setOperationReferenceText(element, message, filenames) {
  element.textContent = message;
  const names = filenames.filter(name => typeof name === 'string' && name.endsWith('.md'));
  if (names.length) linkWiReferences(element, {referenced_wi_names: [...new Set(names)]}, {allowUnlistedDated: false});
}

export function setGlobalError(message, key = message) {
  wiState.refreshFocusRequested = false;
  if (message) reportFailure(withLocation(message), {key, place: 'page'});
  else closeOperationNotice();
}

// ファイル名のコピーの失敗。空文字列では、出したままのコピーの失敗だけを閉じる。 pyfltr: allow-comment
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
    wiState.unconfirmedDetailSave = null;
    byId('detail-announcement').textContent = '';
  }
  setTextMessage(`${dialogName}-alert`, '');
  setTextMessage(`${dialogName}-status`, '');
}

// 失敗ではない結果を操作通知に出す。リンクがなければ6秒で消す。 pyfltr: allow-comment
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

// 結果と、閉じていない失敗を1つの枠に出す。枠の高さには上限があるため、2件以上なら件数を先に示す。 pyfltr: allow-comment
function renderOperationNotice() {
  const notice = byId('operation-notice');
  const output = byId('operation-notice-message');
  const failures = wiState.operationFailures.filter(failure => failure.page);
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
  arrangeNodes(output, nodes);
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

// 操作通知（ui-toast）はスクロール領域の末尾に場所を取る。末尾までスクロールした状態で消すと場所がなくなり、 pyfltr: allow-comment
// スクロール位置が戻される。戻される間は表示を隠して場所だけを残し（data-vacated）、上へスクロールした時に外す。 pyfltr: allow-comment
export function keepOperationNoticeSpace() {
  const notice = byId('operation-notice');
  const scrollArea = notice.closest('.wi-screen-scroll');
  const main = scrollArea?.querySelector(':scope > main');
  if (!main) return;
  // 消す瞬間に測るとレイアウトが確定してスクロール位置が戻されるため、表示中の状態で先に測っておく。 pyfltr: allow-comment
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

// unanswered: 書き込みの応答が届かなかった時に、失敗の文の代わりに出す文。 pyfltr: allow-comment
// staleRecovery: 開いている詳細が最新でない間だけ、`recovery`の代わりに添える文。ほかは`reportFailure`と同じ。 pyfltr: allow-comment
export function deliverOperationFailure(error, {
  prefix = '', recovery = '', staleRecovery = recovery, unanswered = '', ...failure
} = {}) {
  if (unanswered && error.status === undefined && error.wiReason !== undefined) {
    deliverOperationMessage(unanswered, true, [], failure);
    return;
  }
  if (error.outcomeUnknown) prefix = '';
  const text = added => topmostDialog()?.id === 'detail-dialog'
    ? detailFailureMessage(error, prefix, added)
    : `${prefix}${error.message}${added}`;
  deliverOperationMessage(text(recovery), true, [], {staleMessage: text(staleRecovery), ...failure});
}

export function deliverOperationMessage(message, isError = false, filenames = [], failure = {}) {
  const dialog = noticeDialogName();
  // モーダルはtop layerへ描画されるため、ページに固定した通知は`::backdrop`の下に隠れ、暗く表示されて操作も受け付けない。
  // 開いているダイアログがあるときは、そのダイアログ内の結果表示領域へ配送する。
  if (isError) {
    if (dialog) setTextMessage(`${dialog}-status`, '');
    // 失敗の文が、最新でない詳細の案内を兼ねる時は、同じ案内を並べない。 pyfltr: allow-comment
    if (dialog && (failure.staleMessage ?? message) !== message) setTextMessage(`${dialog}-alert`, '');
    reportFailure(dialog ? message : withLocation(message), {filenames, ...failure});
  } else if (dialog) {
    setTextMessage(`${dialog}-alert`, '');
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

// read: ユーザーがダイアログを閉じた時。中に出した失敗を読んだとみなす。 pyfltr: allow-comment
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

// 入力欄へ戻す時に、ダイアログの上端に留まる警告が欄を覆わない位置まで戻す。 pyfltr: allow-comment
export function focusBelowAlert(input, alert) {
  if (input.disabled) return;
  input.focus();
  const covered = alert.getBoundingClientRect().bottom - input.getBoundingClientRect().top;
  const body = input.closest('.dialog-body');
  if (body && covered > 0) body.scrollTop -= covered;
}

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
    // 入力欄へfocusするだけでは直後のエラー表示が本文領域の下に隠れるため、対応するエラーを表示領域の中央までスクロールする。
    if (error) error.scrollIntoView({block: 'center', behavior: 'instant'});
  }
  return invalid;
}

// 欄の元の状態を控えて戻すため、同じ`container`を使う操作は、`key`を1つにして重ねない。 pyfltr: allow-comment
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
