import {createCurrentRead} from "./current_read.js";
import {holdFocus, usable} from "./focus_keeper.js";
import {reloadFromExternalChange} from "./wi.js";
import {AWI_SETTINGS, changedSettings, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {
  answerAttachments, answerInputChanged, currentDetailMode, detailInputChanged,
  openingAnswer, offerAnswerDraft, resetAnswerInput
} from "./wi_detail_inputs.js";
import {answerableEntry, renderDetailView, setDetailMode} from "./wi_detail_view.js";
import {
  api, clearDialogMessages, closeDialog, deliverOperationMessage, detailFailureMessage, dropFailures, openDetailDialog,
  renderDialogMessages, resolveFailure, setGlobalError, setTextMessage
} from "./wi_feedback.js";
import {loadEntries, renderListLoading} from "./wi_list.js";
import {emptyListTarget, entrySelectionFromUrl, refreshCooldownDisplays, stateLabel, writeListUrl} from "./wi_list_render.js";
import {renderMetadata} from "./wi_metadata.js";
import {closeWiReferences, configureWiReferences} from "./wi_reference.js";
import {EDITABLE_STATES, MUTABLE_STATES, byId, deleteEntrySnapshot, entryKey, pendingDetailButton, wiState} from "./wi_state.js";
import {settleUnansweredMutation} from "./wi_mutations.js";
import {isUnanswered} from "./write_request.js";

configureWiReferences(renderDetailView, entry => {
  closeDetailDialog({read: true});
  if (!byId("detail-dialog").open) void selectEntry(entry);
}, filename => api(`/api/entries/${encodeURIComponent(filename)}`, {urgent: true}));

const FOLLOW_END_PX = 48;

function updateCurrentRowSelection() {
  document.querySelectorAll('.entry-select').forEach(button => {
    button.setAttribute('aria-current', String(button.dataset.key === entryKey(wiState.currentEntry)));
  });
}

function markDetailPending(key, delta) {
  const count = (wiState.detailPendingKeys.get(key) || 0) + delta;
  if (count > 0) wiState.detailPendingKeys.set(key, count);
  else wiState.detailPendingKeys.delete(key);
  const row = entryButtonForKey(key)?.closest('.entry-row');
  if (count > 0) row?.setAttribute('aria-busy', 'true');
  else row?.removeAttribute('aria-busy');
}

export function entryButtonForKey(key) {
  return Array.from(document.querySelectorAll('.entry-select')).find(button => button.dataset.key === key) || null;
}

function detailReturnTarget() {
  const currentOrigin = entryButtonForKey(wiState.detailOriginKey);
  if (currentOrigin) return currentOrigin;
  const original = wiState.dialogOrigins.get('detail-dialog');
  if (original?.isConnected) return original;
  return document.querySelector('.entry-select') || emptyListTarget();
}

export function focusLatestPost() {
  const post = byId('uwi-latest-post');
  const body = byId('detail-dialog-body');
  if (!post || !body) return false;
  const first = post === post.parentElement?.firstElementChild;
  const title = first ? post.closest('.uwi-thread')?.previousElementSibling : null;
  const target = title?.matches('h1') ? title : post;
  body.scrollTop += target.getBoundingClientRect().top - body.getBoundingClientRect().top;
  post.focus({preventScroll: true});
  return true;
}

export function announceDetail(message) {
  byId('detail-announcement').textContent = message;
}

function showThreadEnd() {
  const body = byId('detail-dialog-body');
  const toEnd = () => { body.scrollTop = body.scrollHeight; };
  toEnd();
  for (const image of byId('detail-content').querySelectorAll('.uwi-post:last-child img')) {
    if (!image.complete) image.addEventListener('load', toEnd, {once: true});
  }
}

export function displaySentAnswer(entry, message, notice = '') {
  wiState.editingPostId = '';
  resetAnswerInput();
  displayEntry(entry);
  setTextMessage('detail-status', notice);
  showThreadEnd();
  announceDetail(message);
  byId('answer-input').focus();
}

export function revealLatestPost() {
  const post = byId('uwi-latest-post');
  if (!post) return;
  post.scrollIntoView({block: 'start', behavior: 'instant'});
  const covered = Math.max(...['detail-alert', 'detail-status'].map(id => byId(id))
    .map(notice => notice.hidden ? 0 : notice.getBoundingClientRect().bottom));
  byId('detail-dialog-body').scrollTop -= Math.max(0, covered - post.getBoundingClientRect().top);
}

// 開いている入力と、今の状態でも送れるか。`rewrites`は全文を置き換える入力で、描き直すとほかの変更を消す保存ができる。
// pyfltr: allow-comment(判断の理由)
function openedInput() {
  const mode = currentDetailMode();
  if (mode === 'edit') return {mode, rewrites: true, label: '編集', sendable: ({state}) => EDITABLE_STATES.has(state)};
  if (mode === 'user-comment') return {mode, label: 'ユーザーコメントを保存', sendable: entry => entry.user_comment_editable === true};
  if (mode !== 'view') return {mode, label: byId('decision-heading').textContent, sendable: ({state}) => MUTABLE_STATES.has(state)};
  if (!answerInputChanged()) return null;
  return {mode, rewrites: wiState.currentEntry.thread !== true, label: '回答', sendable: answerableEntry};
}

function keepOpenedInput({mode, rewrites, sendable}, {state, cooldown_until, answered}, changed) {
  // 以前の形式の回答欄は、状態を合わせると、送れない状態では隠れる。 pyfltr: allow-comment(判断の理由)
  if (mode !== 'view' || !rewrites || sendable({...wiState.currentEntry, state})) {
    wiState.currentEntry = {...wiState.currentEntry, state, cooldown_until, answered};
  }
  wiState.detailUpdateHeld ||= changed;
  refreshCooldownDisplays();
  setDetailMode(mode);
  updateCurrentRowSelection();
}

const entryChanged = entry => entry.state !== wiState.currentEntry.state || entry.content !== wiState.currentEntry.content;

// 最新の内容を、書いた内容と選びかけの設定を残して示す。更新の通知でも、断られた操作の後でも、描き直すか止めるかはここで決める。
// `kept`は、描き直さずに入力を保ったこと。 pyfltr: allow-comment(判断の理由)
export function showLatest(entry, {keep = true} = {}) {
  const input = openedInput();
  const unable = input && !input.sendable(entry) ? `${stateLabel(entry.state)}へ移動したため${input.label}できません。入力は保持しています。` : '';
  wiState.detailOriginKey = entryKey(entry);
  if (input?.rewrites) {
    const changed = entryChanged(entry);
    keepOpenedInput(input, entry, changed);
    if (changed) stopDetail();
    return {kept: true, guidance: unable || conflictRecovery(true)};
  }
  const body = byId('detail-dialog-body');
  const known = new Set((wiState.currentEntry.posts ?? []).map(post => post.id));
  const arrived = (entry.posts ?? []).some(post => post.author === 'agent' && !known.has(post.id));
  const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight <= FOLLOW_END_PX;
  const editing = wiState.editingPostId !== '';
  const chosen = entry.kind === 'awi' ? changedSettings() : {};
  const {scrollTop} = body;
  displayEntry(entry, {mode: keep && input ? input.mode : 'view'});
  body.scrollTop = scrollTop;
  for (const [key, setting] of Object.entries(chosen)) byId(AWI_SETTINGS[key].control)[AWI_SETTINGS[key].property] = setting;
  syncDetailMutationAvailability();
  if (unable && keep) stopDetail();
  const lostPost = !editing || wiState.editingPostId ? '' :
    '編集していた自分の投稿は、外部で更新されたため、直すことも取り消すこともできません。' +
      (answerInputChanged() ? '書いた文は新しい投稿として送れます。' : '続きは新しい投稿で書いてください。');
  return {lostPost, guidance: lostPost || unable, arrived, follows: arrived && atEnd};
}

export function stopDetail() {
  wiState.detailRefreshRequired = true;
  syncDetailMutationAvailability();
}

export function focusDetail(button) {
  const target = button && button !== document.body && usable(button) ? button : byId('detail-dialog-body');
  target.focus({preventScroll: true});
}

export function displayEntry(entry, {mode = 'view'} = {}) {
  const sameEntry = entryKey(wiState.currentEntry) === entryKey(entry);
  const keepTypedAnswer = sameEntry && answerInputChanged();
  const editable = entry.answer_editable === true && entry.posts?.at(-1)?.id === wiState.editingPostId;
  if (!sameEntry || !editable && !(keepTypedAnswer && isUnanswered(entry.filename))) {
    wiState.editingPostId = '';
  }
  wiState.currentEntry = entry;
  if (!sameEntry) {
    announceDetail('');
    setTextMessage('detail-status', '');
  }
  if (!byId('detail-view')) {
    const template = byId('detail-view-template');
    template.after(template.content.cloneNode(true));
  }
  const body = byId('detail-dialog-body');
  const restoreFocus = sameEntry ? holdFocus(body, {fallback: () => body}) : () => {};
  if (keepTypedAnswer) {
    byId('answer-input').dataset.initialValue = openingAnswer(entry);
    answerAttachments.refresh(entry);
  } else resetAnswerInput();
  wiState.detailRefreshRequired = false;
  wiState.detailUpdateHeld = false;
  if (keepTypedAnswer) renderDialogMessages('detail-alert');
  else setTextMessage('detail-alert', '');
  renderDetailView(entry, byId);
  if (detailRead.target?.filename !== entry.filename) detailRead.adopt({filename: entry.filename});
  detailRead.displayed(entry);
  refreshCooldownDisplays();
  setDetailMode(mode);
  restoreFocus();
  if (!keepTypedAnswer) offerAnswerDraft();
  updateCurrentRowSelection();
  if (entrySelectionFromUrl()) writeListUrl(entry.filename);
}

export const failureKey = (filename, operation) => `${operation}:${filename}`;

function reportDeletedEntry(filename, {reloadList = true} = {}) {
  deliverOperationMessage(`${filename}は削除されたため表示できません。`);
  if (reloadList) void reloadFromExternalChange();
}

function sortKeys(_key, value) {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return value;
  return Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]]));
}

export const detailRead = createCurrentRead({
  screen: 'wi', key: 'detail', message: 'WIの詳細を取得できません。',
  read: async ({filename, pendingKey}, {signal, options, opening}) => {
    const marksRow = opening && pendingKey;
    if (marksRow) markDetailPending(pendingKey, 1);
    try {
      return (await api(`/api/entries/${encodeURIComponent(filename)}`, {signal, urgent: opening, timing: options.timing})).entry;
    } finally {
      if (marksRow) markDetailPending(pendingKey, -1);
    }
  },
  identity: entry => JSON.stringify({...entry, owner: null, updated_at: null}, sortKeys),
  show: (entry, {opening}) => opening ? showOpenedEntry(entry) : showReloadedEntry(entry),
  unchanged: entry => showReloadedEntry(entry, {unchanged: true}),
  refuse: (error, {opening, failure}) => {
    if (opening) refuseOpening(error, failure);
    else if (failure === 'missing') showMissingEntry();
    else reportExternalDetailFailure(error);
  },
  beforeNotice: (_error, {opening}) => {
    if (opening) return;
    invalidateDeleteForUpdate();
    if (takeDeleteInvalidation() && byId('detail-alert').hidden) setTextMessage('detail-alert', DELETE_RECONFIRM_MESSAGE);
  },
  // 詳細から変更操作を送信している間は、開いている詳細の再読込を保留し、保留したことだけを記録する。
  // その間に届く更新通知には操作自身の書込みが含まれ、外部更新として比べると成功した操作に警告を表示する。
  // pyfltr: allow-comment(判断の理由)
  paused: () => Boolean(pendingDetailButton() || wiState.waitingMovePending),
  onBusy: ({opening}) => {
    wiState.detailRequestPending = opening;
    renderListLoading();
  }
});

export async function selectEntry(entry, origin = null, {ignoreNotFound = false} = {}) {
  const target = {
    filename: entry.filename, state: entry.state, origin: origin || document.activeElement, ignoreNotFound,
    pendingKey: origin?.closest('.entry-row') ? entryKey(entry) : ''
  };
  wiState.detailOriginKey = entryKey(entry);
  clearDialogMessages('detail');
  await detailRead.open(target);
}

function showOpenedEntry(entry) {
  const {filename, state, origin} = detailRead.target;
  resolveFailure(`open:${filename}`);
  displayEntry(entry);
  openDetailDialog(origin);
  focusLatestPost();
  if (entry.state !== state) void loadEntries({showLoading: false});
}

function refuseOpening(error, failure) {
  const {filename, ignoreNotFound} = detailRead.target;
  if (wiState.currentEntry) {
    detailRead.adopt({filename: wiState.currentEntry.filename});
    detailRead.displayed(wiState.currentEntry);
  } else detailRead.leave();
  if (failure !== 'missing') setGlobalError(error.message, `open:${filename}`);
  else if (!ignoreNotFound) reportDeletedEntry(filename);
}

export function closeDeleteDialog({restoreFocus = true, read = false} = {}) {
  closeDialog(byId('delete-dialog'), {restoreFocus, read});
  wiState.deleteDialogEntrySnapshot = '';
}

export function invalidateDeleteConfirmation() {
  if (!byId('delete-dialog').open) return false;
  closeDeleteDialog({restoreFocus: false});
  byId('detail-dialog-body').focus();
  return true;
}

let deleteInvalidated = false;

function invalidateDeleteForUpdate() {
  if (invalidateDeleteConfirmation()) deleteInvalidated = true;
}

function takeDeleteInvalidation() {
  const invalidated = deleteInvalidated;
  deleteInvalidated = false;
  return invalidated;
}

const DELETE_RECONFIRM_MESSAGE =
  '外部更新により削除確認を閉じました。詳細を確認し、削除操作をやり直してください。';
const DETAIL_REOPEN_RECOVERY = '詳細を開き直して最新の内容を読み、操作をやり直してください。';

export const EDIT_CONFLICT_RECOVERY =
  '本文をコピーして退避してください。最新の本文を読み込んでも添付の変更は残ります。';

export const conflictRecovery = typed => currentDetailMode() === 'edit' ? EDIT_CONFLICT_RECOVERY :
  DETAIL_REOPEN_RECOVERY + (typed ? '書きかけの入力は、「前回の書きかけを戻す」を押すと戻ります。' : '');

let reloadFailureMessage = null;

function reportExternalDetailFailure(error) {
  invalidateDeleteForUpdate();
  const recovery = takeDeleteInvalidation() ? ` ${DELETE_RECONFIRM_MESSAGE}` : '';
  setTextMessage('detail-alert', detailFailureMessage(error, '', recovery));
  reloadFailureMessage = wiState.dialogMessages.get('detail-alert');
}

function clearReloadFailure() {
  if (reloadFailureMessage && wiState.dialogMessages.get('detail-alert') === reloadFailureMessage) setTextMessage('detail-alert', '');
  reloadFailureMessage = null;
}

export function closeIdleDetailForNotification() {
  if (!byId('detail-dialog').open || document.querySelectorAll('dialog[open]').length !== 1) return;
  if (pendingDetailButton() || wiState.waitingMovePending || detailInputChanged()) return;
  closeDetailDialog({updateUrl: false});
}

export function closeDetailDialog({updateUrl = true, read = false} = {}) {
  const detailDialog = byId('detail-dialog');
  const deleteDialog = byId('delete-dialog');
  const hadOpenDialog = detailDialog.open || deleteDialog.open;
  if (!hadOpenDialog && !wiState.currentEntry) return;
  closeWiReferences();
  const returnTarget = detailReturnTarget();
  detailRead.leave();
  deleteInvalidated = false;
  closeDeleteDialog({restoreFocus: false, read});
  closeDialog(detailDialog, {restoreFocus: false, read});
  wiState.currentEntry = null;
  wiState.editingPostId = '';
  answerAttachments.reset();
  wiState.detailOriginKey = '';
  wiState.detailRefreshRequired = false;
  setTextMessage('detail-alert', '');
  setDetailMode('view');
  updateCurrentRowSelection();
  if (updateUrl && entrySelectionFromUrl()) writeListUrl('');
  if (hadOpenDialog && returnTarget && typeof returnTarget.focus === 'function') returnTarget.focus();
}

export async function restoreEntryFromUrl() {
  const selection = entrySelectionFromUrl();
  if (!selection) {
    if (byId('detail-dialog').open || wiState.currentEntry) closeDetailDialog({updateUrl: false, read: true});
    return;
  }
  const origin = document.querySelector(`.entry-select[data-key="${CSS.escape(entryKey(selection))}"]`);
  await selectEntry(selection, origin, {ignoreNotFound: true});
}

export async function reloadOpenDetailFromExternalChange({timing} = {}) {
  // 届いた内容を先に表示すると、送った時のボタンや入力が変わり、結果を示せなくなる。 pyfltr: allow-comment(判断の理由)
  const reportUnknown = await settleUnansweredMutation();
  closeOutdatedDeleteConfirmation(wiState.currentEntry);
  await detailRead.refresh({timing});
  reportUnknown?.();
}

// 一覧だけが先に新しい状態を読むと、詳細に残った古いボタンを押せる。 pyfltr: allow-comment(判断の理由)
export async function explainUnavailableAction() {
  const {filename} = wiState.currentEntry;
  const {visit} = detailRead;
  await reloadOpenDetailFromExternalChange();
  if (!detailRead.isCurrent(visit) || !byId('detail-dialog').open || wiState.detailRefreshRequired) return;
  dropFailures(failure => failure.unanswered && failure.key.endsWith(`:${filename}`));
  deliverOperationMessage(`${filename}は、もう${stateLabel(wiState.currentEntry.state)}へ移っています。最新の内容を確かめてください。`);
}

function closeOutdatedDeleteConfirmation(entry) {
  if (byId('delete-dialog').open && !pendingDetailButton() && deleteEntrySnapshot(entry) !== wiState.deleteDialogEntrySnapshot) {
    invalidateDeleteForUpdate();
  }
}

export function showMissingEntry() {
  invalidateDeleteConfirmation();
  const {filename} = wiState.currentEntry;
  if (wiState.displayMode === 'waiting' || detailInputChanged()) {
    stopDetail();
    setTextMessage('detail-alert', '項目が削除されました。入力は残っています。必要なら控えてから、閉じるかほかの項目へ移ってください。');
    return;
  }
  resolveFailure(failureKey(filename, 'delete'));
  closeDetailDialog();
  reportDeletedEntry(filename, {reloadList: false});
}

function showReloadedEntry(resolvedEntry, {unchanged = false} = {}) {
  closeOutdatedDeleteConfirmation(resolvedEntry);
  const deleteConfirmationInvalidated = takeDeleteInvalidation();
  clearReloadFailure();
  return showExternalChange(resolvedEntry, deleteConfirmationInvalidated, {unchanged});
}

function renderUnchangedEntry(entry) {
  wiState.currentEntry = entry;
  renderMetadata(entry, byId('detail-metadata'));
}

function showExternalChange(entry, deleteConfirmationInvalidated, {unchanged = false} = {}) {
  const input = openedInput();
  const thread = entry.thread === true;
  // 結果を確かめていない保存は、届いた更新がその保存でも、同じ入力のまま押し直させる。 pyfltr: allow-comment(判断の理由)
  if (input && !(input.mode === 'view' && thread) && (!entryChanged(entry) || isUnanswered(entry.filename))) {
    keepOpenedInput(input, entry, entryChanged(entry));
    return false;
  }
  let kept = false;
  if (unchanged && !wiState.detailRefreshRequired) {
    renderUnchangedEntry(entry);
    if (!thread) setTextMessage('detail-alert', '');
  } else {
    const latest = showLatest(entry);
    ({kept = false} = latest);
    if (input && !(input.mode === 'view' && thread)) {
      const notice = !latest.guidance ? `外部で項目が更新されました。最新の内容を表示しました。${detailInputChanged() ? '書いた内容は残っています。' : ''}` :
        input.sendable(entry) ? `外部で項目が更新されました。${latest.guidance}` : latest.guidance;
      setTextMessage('detail-alert', notice, {inputMode: input.mode});
    } else if (latest.lostPost) deliverOperationMessage(latest.lostPost);
    else if (latest.arrived && input) deliverOperationMessage('エージェントの新しい投稿が届きました。');
    else if (latest.arrived) announceDetail('エージェントの新しい投稿が届きました。');
    if (latest.follows) revealLatestPost();
  }
  if (deleteConfirmationInvalidated) setTextMessage('detail-alert', DELETE_RECONFIRM_MESSAGE);
  return !kept;
}
