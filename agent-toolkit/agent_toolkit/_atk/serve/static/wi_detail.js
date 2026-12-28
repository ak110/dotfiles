import {createCurrentRead} from "./current_read.js";
import {holdFocus, usable} from "./focus_keeper.js";
import {reloadFromExternalChange} from "./wi.js";
import {AWI_SETTINGS, changedSettings} from "./wi_detail_controls.js";
import {judgeDetail, noteLostSettings, openedInput} from "./wi_detail_standing.js";
import {
  answerAttachments, answerInputChanged, detailInputChanged,
  openingAnswer, offerAnswerDraft, resetAnswerInput
} from "./wi_detail_inputs.js";
import {renderDetailView, setDetailMode} from "./wi_detail_view.js";
import {
  api, clearDialogMessages, closeDialog, deliverOperationMessage, detailFailureMessage, dropFailures, openDetailDialog,
  resolveFailure, setGlobalError, setTextMessage
} from "./wi_feedback.js";
import {loadEntries, renderListLoading} from "./wi_list.js";
import {emptyListTarget, entrySelectionFromUrl, refreshCooldownDisplays, writeListUrl} from "./wi_list_render.js";
import {renderMetadata} from "./wi_metadata.js";
import {closeWiReferences, configureWiReferences} from "./wi_reference.js";
import {byId, deleteEntrySnapshot, entryKey, pendingDetailButton, wiState} from "./wi_state.js";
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

function keepOpenedInput({mode, rewrites, sendable}, {state, cooldown_until, answered}) {
  // 以前の形式の回答欄は、状態を合わせると、送れない状態では隠れる。 pyfltr: allow-comment(判断の理由)
  if (mode !== 'view' || !rewrites || sendable({...wiState.currentEntry, state})) {
    wiState.currentEntry = {...wiState.currentEntry, state, cooldown_until, answered};
  }
  refreshCooldownDisplays();
  setDetailMode(mode);
  updateCurrentRowSelection();
}

// 読んだ最新の内容を、書いた内容と選びかけの設定を残して示す。更新の通知でも、断られた操作の後でも、ここを通す。
// 描き直さずに欄を保った時は`kept`を返す。 pyfltr: allow-comment(判断の理由)
export function receiveLatest(entry, {keep = true, unchanged = false} = {}) {
  const input = openedInput();
  const shown = wiState.currentEntry;
  const answering = input?.mode === 'view' && entry.thread === true;
  const changed = entry.state !== shown.state || entry.content !== shown.content;
  noteLostSettings(entry);
  wiState.detailOriginKey = entryKey(entry);
  wiState.detailLatest = {entry};
  wiState.detailNews.readFailure = '';
  if (input && !answering && (input.rewrites || !changed || isUnanswered(entry.filename))) {
    keepOpenedInput(input, entry);
    judgeDetail();
    return {kept: true};
  }
  if (unchanged && !wiState.detailRefreshRequired) {
    wiState.currentEntry = entry;
    renderMetadata(entry, byId('detail-metadata'));
    judgeDetail();
    return {};
  }
  const body = byId('detail-dialog-body');
  const known = new Set((shown.posts ?? []).map(post => post.id));
  const arrived = (entry.posts ?? []).some(post => post.author === 'agent' && !known.has(post.id));
  const follows = arrived && body.scrollHeight - body.scrollTop - body.clientHeight <= FOLLOW_END_PX;
  wiState.detailNews.updated = Boolean(input) && !answering;
  displayEntry(entry, {mode: keep && input ? input.mode : 'view'});
  return {arrived, follows, drafting: answering};
}

export function focusDetail(button) {
  const target = button && button !== document.body && usable(button) ? button : byId('detail-dialog-body');
  target.focus({preventScroll: true});
}

export function displayEntry(entry, {mode = 'view'} = {}) {
  const sameEntry = entryKey(wiState.currentEntry) === entryKey(entry);
  const keepTypedAnswer = sameEntry && answerInputChanged();
  const editable = entry.answer_editable === true && entry.posts?.at(-1)?.id === wiState.editingPostId;
  const chosen = sameEntry && entry.kind === 'awi' ? changedSettings() : {};
  if (!sameEntry) wiState.detailNews = {};
  if (!sameEntry || !editable && !(keepTypedAnswer && isUnanswered(entry.filename))) {
    if (sameEntry && wiState.editingPostId) wiState.detailNews.lostPost = true;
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
  const {scrollTop} = body;
  const restoreFocus = sameEntry ? holdFocus(body, {fallback: () => body}) : () => {};
  if (keepTypedAnswer) {
    byId('answer-input').dataset.initialValue = openingAnswer(entry);
    answerAttachments.refresh(entry);
  } else resetAnswerInput();
  wiState.detailLatest = {entry};
  renderDetailView(entry, byId);
  if (detailRead.target?.filename !== entry.filename) detailRead.adopt({filename: entry.filename});
  detailRead.displayed(entry);
  refreshCooldownDisplays();
  setDetailMode(mode);
  for (const [key, setting] of Object.entries(chosen)) byId(AWI_SETTINGS[key].control)[AWI_SETTINGS[key].property] = setting;
  restoreFocus();
  // 知らせを出した後に戻すと、入力欄が知らせの高さだけ動く。 pyfltr: allow-comment(判断の理由)
  if (sameEntry) body.scrollTop = scrollTop;
  judgeDetail();
  if (sameEntry && byId('detail-dialog').contains(document.activeElement)) focusDetail(document.activeElement);
  if (!keepTypedAnswer) offerAnswerDraft();
  updateCurrentRowSelection();
  if (entrySelectionFromUrl()) writeListUrl(entry.filename);
}

export const failureKey = (filename, operation) => `${operation}:${filename}`;

function reportDeletedEntry(filename, {reloadList = true, lost = ''} = {}) {
  deliverOperationMessage(`${filename}は削除されたため表示できません。${lost}`);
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
    judgeDetail();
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

function invalidateDeleteForUpdate() {
  if (invalidateDeleteConfirmation()) wiState.detailNews.deleteClosed = true;
}

function reportExternalDetailFailure(error) {
  invalidateDeleteForUpdate();
  wiState.detailNews.readFailure = detailFailureMessage(error);
  judgeDetail();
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
  closeDeleteDialog({restoreFocus: false, read});
  closeDialog(detailDialog, {restoreFocus: false, read});
  wiState.currentEntry = null;
  wiState.editingPostId = '';
  answerAttachments.reset();
  wiState.detailOriginKey = '';
  wiState.detailRefreshRequired = false;
  wiState.detailLatest = {};
  wiState.detailNews = {};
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
  wiState.detailNews.moved = wiState.currentEntry.state;
  judgeDetail();
}

function closeOutdatedDeleteConfirmation(entry) {
  if (byId('delete-dialog').open && !pendingDetailButton() && deleteEntrySnapshot(entry) !== wiState.deleteDialogEntrySnapshot) {
    invalidateDeleteForUpdate();
  }
}

export function showMissingEntry() {
  invalidateDeleteConfirmation();
  const {filename} = wiState.currentEntry;
  const lost = noteLostSettings();
  if (wiState.displayMode === 'waiting' || detailInputChanged()) {
    wiState.detailLatest = {missing: true};
    judgeDetail();
    return;
  }
  resolveFailure(failureKey(filename, 'delete'));
  closeDetailDialog();
  reportDeletedEntry(filename, {reloadList: false, lost});
}

function showReloadedEntry(entry, {unchanged = false} = {}) {
  closeOutdatedDeleteConfirmation(entry);
  const {kept, arrived, follows, drafting} = receiveLatest(entry, {unchanged});
  if (arrived && !wiState.detailNews.lostPost) {
    if (drafting) deliverOperationMessage('エージェントの新しい投稿が届きました。');
    else announceDetail('エージェントの新しい投稿が届きました。');
  }
  if (follows) revealLatestPost();
  return !kept;
}
