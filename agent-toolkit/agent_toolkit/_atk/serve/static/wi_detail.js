// WI詳細の表示・選択と外部更新時の入力保護。
import {BASE_PATH} from "./common.js";
import {createCurrentRead} from "./current_read.js";
import {reloadFromExternalChange} from "./wi.js";
import {syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {
  answerAttachments, answerDraft, answerInputChanged, answerSavedIn, currentDetailMode, detailInputChanged,
  inputStartedSince, openingAnswer, resetAnswerInput, restoreAnswerDraft
} from "./wi_detail_inputs.js";
import {answerableEntry, renderDetailView, setDetailMode} from "./wi_detail_view.js";
import {
  api, clearDialogMessages, closeDialog, deliverOperationMessage, detailFailureMessage, openDetailDialog,
  renderDialogMessages, resolveFailure, setGlobalError, setTextMessage
} from "./wi_feedback.js";
import {loadEntries, renderListLoading} from "./wi_list.js";
import {entrySelectionFromUrl, refreshCooldownDisplays, stateLabel} from "./wi_list_render.js";
import {renderMetadata} from "./wi_metadata.js";
import {closeWiReferences, configureWiReferences, entryPageUrl} from "./wi_reference.js";
import {byId, deleteEntrySnapshot, entryKey, pendingDetailButton, wiState} from "./wi_state.js";

configureWiReferences(renderDetailView, entry => {
  closeDetailDialog({read: true});
  if (!byId("detail-dialog").open) void selectEntry(entry);
}, filename => api(`/api/entries/${encodeURIComponent(filename)}`));

// 末尾からこの距離までは、末尾を見ているとみなして届いた投稿まで進む。 pyfltr: allow-comment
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
  const firstRow = document.querySelectorAll('.entry-select')[0];
  if (firstRow) return firstRow;
  const emptyAction = [
    byId('empty-clear-button'), byId('empty-all-states-button'), byId('empty-all-periods-button'), byId('empty-create-button')
  ]
    .find(button => !button.hidden);
  return emptyAction || byId('search-input');
}

// 2件以上のやりとりは、開いた直後に最新のエージェントの投稿へフォーカスを置いて表示する。 pyfltr: allow-comment
// 最新のエージェントの投稿が1件目なら、表題（問い）を表示域に収める位置から表示する。 pyfltr: allow-comment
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

// 画面で見えている変化を、支援技術にだけ伝える。 pyfltr: allow-comment
export function announceDetail(message) {
  byId('detail-announcement').textContent = message;
}

// やりとりの末尾を見せる。画像は読み込みの後に高さが決まるため、その時にもう一度合わせる。 pyfltr: allow-comment
function showThreadEnd() {
  const body = byId('detail-dialog-body');
  const toEnd = () => { body.scrollTop = body.scrollHeight; };
  toEnd();
  for (const image of byId('detail-content').querySelectorAll('.uwi-post:last-child img')) {
    if (!image.complete) image.addEventListener('load', toEnd, {once: true});
  }
}

// 送った投稿か、書き換えた結果を、開いたままのやりとりに表示する。 pyfltr: allow-comment
export function displaySentAnswer(entry, message) {
  wiState.editingPostId = '';
  resetAnswerInput();
  displayEntry(entry);
  restoreAnswerDraft();
  showThreadEnd();
  announceDetail(message);
  byId('answer-input').focus();
}

// 最新のエージェントの投稿を、上端に重なる通知を避けて見せる。 pyfltr: allow-comment
function revealLatestPost() {
  const post = byId('uwi-latest-post');
  if (!post) return;
  post.scrollIntoView({block: 'start', behavior: 'instant'});
  const covered = Math.max(...['detail-alert', 'detail-status'].map(id => byId(id))
    .map(notice => notice.hidden ? 0 : notice.getBoundingClientRect().bottom));
  byId('detail-dialog-body').scrollTop -= Math.max(0, covered - post.getBoundingClientRect().top);
}

// 外部の更新を、書きかけを残して表示する。`unsent`は、送る直前の更新で送信を止めた時の失敗の扱い。 pyfltr: allow-comment
export function displayArrivedEntry(entry, {unsent = null} = {}) {
  const body = byId('detail-dialog-body');
  const known = new Set((wiState.currentEntry.posts ?? []).map(post => post.id));
  const arrived = (entry.posts ?? []).some(post => post.author === 'agent' && !known.has(post.id));
  const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight <= FOLLOW_END_PX;
  const editing = wiState.editingPostId !== '';
  const scrollTop = body.scrollTop;
  displayEntry(entry);
  body.scrollTop = scrollTop;
  const drafting = answerInputChanged();
  if (editing && !wiState.editingPostId) {
    deliverOperationMessage('編集していた自分の投稿は、外部で更新されたため、直すことも取り消すこともできません。' +
      (drafting ? '書いた文は新しい投稿として送れます。' : '続きは新しい投稿で書いてください。'), unsent !== null, [], unsent ?? {});
  } else if (unsent) {
    deliverOperationMessage(`${arrived ? '新しい投稿が届いた' : '外部で更新された'}ため、まだ送っていません。` +
      '読んでから、もう一度送信してください。', true, [], unsent);
  } else if (arrived && drafting) deliverOperationMessage('エージェントの新しい投稿が届きました。');
  else if (arrived) announceDetail('エージェントの新しい投稿が届きました。');
  if (unsent || arrived && atEnd) revealLatestPost();
}

export function displayEntry(entry) {
  // 同じ項目の再表示（外部変更の反映など）では、入力途中の回答を保持する。
  const sameEntry = entryKey(wiState.currentEntry) === entryKey(entry);
  const changed = sameEntry && answerInputChanged();
  const saved = changed && answerSavedIn(entry);
  const keepTypedAnswer = changed && !saved;
  if (saved) answerDraft.forget();
  // 書き換え中の投稿が最後でなくなれば、残した入力は新しい投稿になる。 pyfltr: allow-comment
  if (!sameEntry || saved || entry.answer_editable !== true || entry.posts?.at(-1)?.id !== wiState.editingPostId) {
    wiState.editingPostId = '';
  }
  wiState.currentEntry = entry;
  if (!sameEntry) {
    // 前の項目の知らせを、移った先の項目のものと誤認させない。 pyfltr: allow-comment
    announceDetail('');
    setTextMessage('detail-status', '');
  }
  if (!byId('detail-view')) {
    const template = byId('detail-view-template');
    template.after(template.content.cloneNode(true));
  }
  if (keepTypedAnswer) {
    byId('answer-input').dataset.initialValue = openingAnswer(entry);
    answerAttachments.refresh(entry);
  } else resetAnswerInput();
  wiState.detailRefreshRequired = false;
  byId('decision-note').value = '';
  if (keepTypedAnswer) renderDialogMessages('detail-alert');
  else setTextMessage('detail-alert', '');
  renderDetailView(entry, byId);
  // 取得済みの項目へ移った時も、表示した項目をその後の読み直しの対象にする。 pyfltr: allow-comment
  if (detailRead.target?.filename !== entry.filename) detailRead.adopt({filename: entry.filename});
  detailRead.displayed(entry);
  refreshCooldownDisplays();
  setDetailMode('view');
  if (!sameEntry) restoreAnswerDraft();
  updateCurrentRowSelection();
  if (entrySelectionFromUrl()) history.replaceState({atkEntry: true}, '', entryPageUrl(entry));
}

// 項目への操作の失敗を見分ける名前。 pyfltr: allow-comment
export const failureKey = (filename, operation) => `${operation}:${filename}`;

// 一覧の行と開いている詳細の対象は、外部操作で移動・削除され得る。移動はサーバーが全状態から最新の状態を
// 探して返すため、詳細APIの404は削除済みを意味する。エンドユーザーへ再操作を求めず、削除済みの通知と一覧の更新を行う。
function reportDeletedEntry(filename, {reloadList = true} = {}) {
  deliverOperationMessage(`${filename}は削除されたため表示できません。`);
  if (reloadList) void reloadFromExternalChange();
}

// 操作の応答と詳細の取得は、同じ項目でもキーの並びが違う。 pyfltr: allow-comment
function sortKeys(_key, value) {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return value;
  return Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]]));
}

// 詳細を1件読んで表示する。開く時も、変更の通知で読み直す時も、ここを通す。 pyfltr: allow-comment
export const detailRead = createCurrentRead({
  screen: 'wi', key: 'detail', message: 'WIの詳細を取得できません。',
  read: async ({filename, pendingKey}, {signal, options, opening}) => {
    const marksRow = opening && pendingKey;
    if (marksRow) markDetailPending(pendingKey, 1);
    try {
      return (await api(`/api/entries/${encodeURIComponent(filename)}`, {signal, timing: options.timing})).entry;
    } finally {
      if (marksRow) markDetailPending(pendingKey, -1);
    }
  },
  // キーと値の欄だけに出し、本文が同じでも進む値は除く。その欄は、本文を描き直さずに替える。 pyfltr: allow-comment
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
  // 詳細から変更操作を送信している間は、開いている詳細の再読込を保留し、保留したことだけを記録する。 pyfltr: allow-comment
  // その間に届く更新通知には操作自身の書込みが含まれ、外部更新として比べると成功した操作に警告を表示する。 pyfltr: allow-comment
  // 操作によっては項目の状態も変わり、詳細の表示が書き換わる。保留した再読込は失敗時にだけ実行する。 pyfltr: allow-comment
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
  // 前の項目の詳細が開いたままなら、その項目へ戻す。 pyfltr: allow-comment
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

// 外部の更新で削除の確認を閉じたことを、次の表示で1回だけ知らせる。 pyfltr: allow-comment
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
export const DETAIL_CONFLICT_RECOVERY =
  '詳細を開き直して最新の内容を読み、操作をやり直してください。書きかけの入力は残ります。';

export const EDIT_CONFLICT_RECOVERY =
  '本文の入力はコピーして退避してください。' +
  '「最新の内容を読み込む」で本文を最新へ置き換え、必要な変更だけを反映して保存してください。添付の変更は残ります。';

export const DELETE_CONFLICT_MESSAGE =
  '外部更新により削除確認を閉じました。詳細を閉じて開き直してから削除してください。';

// 読み直しの失敗の文。読み直せたら消す。 pyfltr: allow-comment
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

// 通知の対象を開く前に、入力も送信中の操作も無い閲覧だけの詳細を閉じる。閉じない詳細は残り、画面は新しいウィンドウでの表示へ回す。 pyfltr: allow-comment
export function closeIdleDetailForNotification() {
  if (!byId('detail-dialog').open || document.querySelectorAll('dialog[open]').length !== 1) return;
  if (pendingDetailButton() || wiState.waitingMovePending || detailInputChanged()) return;
  closeDetailDialog({updateUrl: false});
}

// read: ユーザーが詳細を閉じた時。画面が結果を受けて閉じた時は、中の失敗を操作通知へ移す。 pyfltr: allow-comment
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
  wiState.unconfirmedDetailSave = null;
  wiState.detailOriginKey = '';
  wiState.detailRefreshRequired = false;
  setTextMessage('detail-alert', '');
  setDetailMode('view');
  updateCurrentRowSelection();
  if (updateUrl && globalThis.location?.pathname === `${BASE_PATH}/` && entrySelectionFromUrl()) {
    history.replaceState({atkEntry: false}, '', `${BASE_PATH}/`);
  }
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

export function refreshUserCommentMode(entry, message) {
  const input = byId('user-comment-input');
  const value = input.value;
  wiState.detailOriginKey = entryKey(entry);
  displayEntry(entry);
  input.value = value;
  setDetailMode('user-comment');
  setTextMessage('detail-alert', message, {inputMode: 'user-comment'});
  input.focus();
}

export async function reloadOpenDetailFromExternalChange({timing} = {}) {
  closeOutdatedDeleteConfirmation(wiState.currentEntry);
  await detailRead.refresh({timing});
}

function closeOutdatedDeleteConfirmation(entry) {
  if (byId('delete-dialog').open && !pendingDetailButton() && deleteEntrySnapshot(entry) !== wiState.deleteDialogEntrySnapshot) {
    invalidateDeleteForUpdate();
  }
}

function showMissingEntry() {
  invalidateDeleteConfirmation();
  const {filename} = wiState.currentEntry;
  if (wiState.displayMode === 'waiting') {
    wiState.detailRefreshRequired = true;
    syncDetailMutationAvailability();
    setTextMessage('detail-alert', '項目が削除されました。入力は残っています。必要なら控えてから、閉じるかほかの項目へ移ってください。');
    return;
  }
  resolveFailure(failureKey(filename, 'delete'));
  closeDetailDialog();
  reportDeletedEntry(filename, {reloadList: false});
}

// 読み直した項目を表示する。内容を表示へ出さなかった時は`false`を返す。 pyfltr: allow-comment
function showReloadedEntry(resolvedEntry, {unchanged = false} = {}) {
  const {filename} = resolvedEntry;
  const detailChanged = resolvedEntry.state !== wiState.currentEntry.state ||
    resolvedEntry.content !== wiState.currentEntry.content;
  closeOutdatedDeleteConfirmation(resolvedEntry);
  const deleteConfirmationInvalidated = takeDeleteInvalidation();
  clearReloadFailure();
  const unconfirmed = wiState.unconfirmedDetailSave;
  if (unconfirmed && detailRead.isCurrent(unconfirmed.visit) && unconfirmed.filename === filename) {
    if (unconfirmed.matchesSaved(resolvedEntry)) {
      unconfirmed.saved = true;
      wiState.unconfirmedDetailSave = null;
      resolveFailure(unconfirmed.failure);
      const message = unconfirmed.savedText?.(resolvedEntry) ?? `${filename}の入力は保存済みです。`;
      if (inputStartedSince(unconfirmed.input)) {
        return showExternalChange(resolvedEntry, deleteConfirmationInvalidated, {cause: message});
      }
      wiState.detailOriginKey = entryKey(resolvedEntry);
      displayEntry(resolvedEntry);
      if (unconfirmed.onSuccess) return unconfirmed.onSuccess(message);
      setTextMessage('detail-status', message);
      return true;
    }
    if (detailChanged) wiState.unconfirmedDetailSave = null;
  }
  return showExternalChange(resolvedEntry, deleteConfirmationInvalidated, {unchanged});
}

function renderUnchangedEntry(entry) {
  wiState.currentEntry = entry;
  renderMetadata(entry, byId('detail-metadata'));
}

// 読み直した内容を、書いている途中の入力を保って表示する。保てない欄では表示を変えず、保存を止めて知らせる。 pyfltr: allow-comment
// cause: 変わった理由。通知が重なって読めなくならないよう、次にすることと1つの文にする。 pyfltr: allow-comment
// unchanged: 表示中の内容と同じか。同じなら描き直さず、選んだ文字と読む位置を保つ。内容を表示へ出さなかった時は`false`を返す。 pyfltr: allow-comment
function showExternalChange(
  resolvedEntry, deleteConfirmationInvalidated, {cause = '外部で項目が更新されました。', unchanged = false} = {}
) {
  const detailChanged = resolvedEntry.state !== wiState.currentEntry.state ||
    resolvedEntry.content !== wiState.currentEntry.content;
  const mode = currentDetailMode();
  if (mode === 'user-comment' && detailChanged) {
    const message = resolvedEntry.user_comment_editable === true
      ? `${cause}入力を保持して最新内容を再取得しました。`
      : `${stateLabel(resolvedEntry.state)}へ移動したためユーザーコメントを保存できません。入力は保持しています。`;
    refreshUserCommentMode(resolvedEntry, message);
    updateCurrentRowSelection();
    return true;
  }
  // 編集・採否のモードと、閲覧中に入力途中の回答がある場合は、入力を保持して保存を止める。
  // 入力が最新内容の回答と同じなら保存済みである（commitだけ失敗した保存の再表示など）ため、保護せずに表示を更新する。
  // 会話の回答欄では、書きかけを残したまま最新のやりとりを表示し、続けて送れるようにする。 pyfltr: allow-comment
  if (mode === 'view' && resolvedEntry.thread === true && answerableEntry(resolvedEntry)) {
    wiState.detailOriginKey = entryKey(resolvedEntry);
    if (!unchanged || wiState.detailRefreshRequired) displayArrivedEntry(resolvedEntry);
    else renderUnchangedEntry(resolvedEntry);
    if (deleteConfirmationInvalidated) setTextMessage('detail-alert', DELETE_RECONFIRM_MESSAGE);
    return true;
  }
  const unsavedAnswer = answerInputChanged() && !answerSavedIn(resolvedEntry);
  if (mode !== 'view' || unsavedAnswer) {
    wiState.currentEntry = {...wiState.currentEntry, state: resolvedEntry.state};
    wiState.detailOriginKey = entryKey(wiState.currentEntry);
    if (detailChanged) {
      // 回復操作を求めた後の通知は、保存失敗などの具体的な理由を一般警告で上書きしない。
      if (!wiState.detailRefreshRequired) {
        setTextMessage(
          'detail-alert',
          cause + (mode === 'edit' ? EDIT_CONFLICT_RECOVERY : DETAIL_CONFLICT_RECOVERY)
        );
      }
      wiState.detailRefreshRequired = true;
      setDetailMode(mode);
    }
    updateCurrentRowSelection();
    return false;
  }
  wiState.detailOriginKey = entryKey(resolvedEntry);
  if (unchanged && !wiState.detailRefreshRequired) {
    renderUnchangedEntry(resolvedEntry);
    setTextMessage('detail-alert', '');
  } else displayEntry(resolvedEntry);
  if (deleteConfirmationInvalidated) setTextMessage('detail-alert', DELETE_RECONFIRM_MESSAGE);
  return true;
}
