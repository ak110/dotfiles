import {markUnedited} from "./common.js";
import {confirmAction} from "./confirm_dialog.js";
import {REFERENCE, createAttachmentInput} from "./wi_attachments.js";
import {detailRead, explainUnavailableAction, failureKey, focusDetail, reloadOpenDetailFromExternalChange} from "./wi_detail.js";
import {syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {detailOutdated, judgeDetail, retireDetailResult} from "./wi_detail_standing.js";
import {answerableEntry, rememberReadingPosition, renderDetailView, setDetailMode} from "./wi_detail_view.js";
import {
  answerDraftDetail, answerDraftSaved, answerDraftTarget, bindFieldDraft, editDraftSaved,
  offerCommentDraft, offerDecisionDraft
} from "./wi_drafts.js";
import {
  api, clearDetailInputFailure, detailFailureMessage, focusWithActions, reportFailure, revealActions, setFieldError, setTextMessage
} from "./wi_feedback.js";
import {MUTABLE_STATES, byId, entryKey, pendingDetailButton, wiState} from "./wi_state.js";

export const editAttachments = createAttachmentInput({
  prefix: 'edit', dropZone: byId('detail-dialog'), refusal: () => byId('edit-panel').hidden ? null : ''
});

export const answerAttachments = createAttachmentInput({
  prefix: 'answer', contentId: 'answer-input', dropZone: byId('detail-dialog'),
  refusal: () => byId('answer-panel').hidden || wiState.currentEntry?.thread !== true ? null : '',
  owned: editingPostAttachments
});

export const editDraft = bindFieldDraft({
  control: byId('edit-content'), attachments: editAttachments,
  key: () => wiState.currentEntry && !byId('edit-panel').hidden ? `edit:${wiState.currentEntry.filename}` : '',
  base: () => wiState.currentEntry.content,
  changed: editInputChanged,
  restore: restoreEditDraft
});

export const answerDraft = bindFieldDraft({
  control: byId('answer-input'), before: byId('answer-row'), attachments: answerAttachments,
  key: () => answerableEntry(wiState.currentEntry) ? answerDraftTarget(wiState.currentEntry).key : '',
  base: () => wiState.currentEntry.thread === true ? wiState.currentEntry.posts?.at(-1)?.id ?? '' : wiState.currentEntry.answer || '',
  changed: answerInputChanged,
  editingPost: () => wiState.editingPostId,
  restore: draft => {
    const entry = wiState.currentEntry;
    answerDraft.fill(draft, entry, answerDraftDetail(entry, draft, answerDraftTarget(entry).post));
    syncDetailMutationAvailability();
  }
});

function editingPostAttachments(entry) {
  if (!wiState.editingPostId) return new Set();
  const names = posts => posts.flatMap(post =>
    [...`${post.body ?? ''}\n${post.verification ?? ''}`.matchAll(REFERENCE)].map(match => match[1]));
  const others = new Set(names(entry.posts.filter(post => post.id !== wiState.editingPostId)));
  return new Set(names(entry.posts.filter(post => post.id === wiState.editingPostId)).filter(name => !others.has(name)));
}

export function detailInputChanged() {
  const mode = currentDetailMode();
  return mode === 'edit' && editInputChanged() ||
    answerInputChanged() ||
    mode === 'user-comment' && byId('user-comment-input').value !== (wiState.currentEntry?.user_comment || '') ||
    mode.startsWith('decide-') && byId('decision-note').value !== '';
}

export function currentDetailMode() {
  if (!byId('edit-panel').hidden) return 'edit';
  if (!byId('user-comment-panel').hidden) return 'user-comment';
  if (!byId('decision-panel').hidden) return `decide-${byId('decision-panel').dataset.action}`;
  return 'view';
}

export function detailInputs() {
  return JSON.stringify([
    currentDetailMode(), ...[...byId('detail-dialog').querySelectorAll('textarea, select')].map(field => field.value)
  ]);
}

export function openInput() {
  const mode = currentDetailMode();
  if (mode === 'view') return '';
  return mode.startsWith('decide-') ? `${mode}:${byId('decision-note').value}` : mode;
}

export function inputStartedSince(sent) {
  return openInput() !== '' && openInput() !== sent;
}

let restoreReadingPosition;

// 前の操作の結果で、新しい入力の停止と案内を決めない。 pyfltr: allow-comment(判断の理由)
function openInputMode(mode) {
  restoreReadingPosition = rememberReadingPosition(true);
  setDetailMode(mode);
  retireDetailResult();
  judgeDetail();
}

export function enterEdit() {
  if (!wiState.currentEntry) return;
  resetEditInput();
  openInputMode('edit');
  offerEditDraft();
  byId('edit-content').focus();
  byId('edit-panel').querySelector('[data-draft-notice]:not([hidden])')?.scrollIntoView({block: 'nearest', behavior: 'instant'});
}

function resetEditInput() {
  byId('edit-content').value = wiState.currentEntry.content;
  editAttachments.reset(wiState.currentEntry);
  editDraft.hide();
}

function offerEditDraft() {
  const draft = editDraft.read();
  if (!draft) return;
  if (editDraftSaved(wiState.currentEntry, draft)) editDraft.forget();
  else editDraft.offer();
}

function restoreEditDraft(draft) {
  const entry = wiState.currentEntry;
  editDraft.fill(draft, entry);
  if (draft.base === entry.content) return;
  wiState.currentEntry = {...entry, content: draft.base};
  wiState.detailLatest = {latest: entry};
  judgeDetail();
}

export function refreshEditAttachments(entry) {
  if (!editAttachments.refresh(entry)) return false;
  wiState.currentEntry = {...wiState.currentEntry, attachments: entry.attachments};
  renderDetailView(wiState.currentEntry, byId);
  return true;
}

function editInputChanged() {
  return byId('edit-content').value !== wiState.currentEntry?.content || editAttachments.changed();
}

export async function reloadEditFromLatest() {
  const entry = wiState.currentEntry;
  if (!entry || byId('edit-panel').hidden) return;
  const {visit} = detailRead;
  const current = () => detailRead.isCurrent(visit) && !byId('edit-panel').hidden;
  if (byId('edit-content').value !== entry.content) {
    const confirmed = await confirmAction({
      title: '本文の置き換えの確認', text: '入力した本文を最新の内容に置き換えますか？', action: '本文を置き換える', danger: true,
    });
    if (!confirmed || !current()) return;
  }
  const replaced = byId('edit-content').value;
  let latest;
  try {
    latest = (await api(`/api/entries/${encodeURIComponent(entry.filename)}`, {prompt: true})).entry;
  } catch (error) {
    if (current()) reportFailure(detailFailureMessage(error, '最新の内容を読み込めませんでした。 '), {key: failureKey(entry.filename, 'reload-edit'), inputMode: 'edit'});
    return;
  }
  if (!current() || byId('edit-content').value !== replaced) return;
  detailRead.outdate();
  wiState.currentEntry = latest;
  wiState.detailOriginKey = entryKey(latest);
  wiState.detailLatest = {latest};
  byId('edit-content').value = latest.content;
  editAttachments.load(latest);
  clearDetailInputFailure('edit');
  renderDetailView(latest, byId);
  detailRead.displayed(latest);
  setDetailMode('edit');
  judgeDetail();
  editDraft.store();
  byId('edit-content').focus();
}

export function answerInputChanged() {
  const answerable = answerableEntry(wiState.currentEntry);
  return answerable && (byId('answer-input').value !== openingAnswer(wiState.currentEntry) || answerAttachments.changed());
}

export function openingAnswer(entry) {
  return entry.thread === true && !wiState.editingPostId ? '' : entry.answer || '';
}

export function resetAnswerInput() {
  byId('answer-input').value = openingAnswer(wiState.currentEntry);
  markUnedited(byId('answer-input'));
  setFieldError(byId('answer-input'), byId('answer-input-error'), '');
  answerAttachments.reset(wiState.currentEntry);
  answerDraft.hide();
}

export function offerAnswerDraft() {
  const entry = wiState.currentEntry;
  const draft = answerDraft.read();
  if (!draft) return;
  if (!answerDraftSaved(entry, draft)) answerDraft.offer();
  else if (!entry.thread) answerDraft.forget();
}

export function enterAnswerEdit() {
  const entry = wiState.currentEntry;
  if (!entry || entry.answer_editable !== true || wiState.detailRefreshRequired || pendingDetailButton()) return;
  wiState.editingPostId = entry.posts.at(-1).id;
  wiState.editingEntry = entry;
  wiState.detailNews.lostPost = false;
  resetAnswerInput();
  offerAnswerDraft();
  openInputMode('view');
  byId('answer-input').focus();
}

function cancelAnswerEdit() {
  wiState.editingPostId = '';
  resetAnswerInput();
  offerAnswerDraft();
  setDetailMode('view');
  byId('edit-answer-button')?.focus();
}

export function enterUserComment() {
  if (!wiState.currentEntry || wiState.currentEntry.user_comment_editable !== true) return;
  byId('user-comment-input').value = wiState.currentEntry.user_comment || '';
  openInputMode('user-comment');
  offerCommentDraft();
  focusWithActions(byId('user-comment-input'));
}

export function enterDecision(action) {
  if (!wiState.currentEntry || wiState.detailRefreshRequired) return;
  if (!MUTABLE_STATES.has(wiState.currentEntry.state)) {
    void explainUnavailableAction();
    return;
  }
  if (action === 'reject' && wiState.currentEntry.kind !== 'awi') return;
  byId('decision-note').value = '';
  openInputMode(`decide-${action}`);
  offerDecisionDraft();
  byId('decision-note').focus();
}

function returnToView(button) {
  setDetailMode('view');
  wiState.detailNews.refreshing = detailOutdated();
  judgeDetail();
  focusDetail(button);
  restoreReadingPosition?.();
  if (!wiState.detailNews.refreshing) return;
  void showLatestAfterCancel(button);
}

async function showLatestAfterCancel(button) {
  const {filename} = wiState.currentEntry;
  await reloadOpenDetailFromExternalChange();
  if (!byId('detail-dialog').open || wiState.currentEntry?.filename !== filename) return;
  wiState.detailNews.refreshing = false;
  if (judgeDetail().stopped) return;
  if (document.activeElement === byId('detail-dialog-body')) focusDetail(button);
  if (wiState.dialogMessages.has('detail-status')) return;
  setTextMessage('detail-status', '編集中に外部で更新されたため、最新の内容を表示しました。');
}

function cancelDetailEdit() {
  if (!wiState.currentEntry) return;
  const editing = !byId('edit-panel').hidden;
  clearDetailInputFailure(editing ? 'edit' : 'user-comment');
  returnToView(byId(editing ? 'edit-button' : 'user-comment-button'));
}

byId('user-comment-input').addEventListener('input', event => revealActions(event.target));
byId('cancel-decision-button').addEventListener('click', () => {
  const action = byId('decision-panel').dataset.action;
  clearDetailInputFailure(`decide-${action}`);
  if (action === 'reject') byId('detail-more').open = true;
  returnToView(byId(`${action}-button`));
});
byId('cancel-answer-edit-button').addEventListener('click', cancelAnswerEdit);
byId('cancel-detail-edit-button').addEventListener('click', cancelDetailEdit);
byId('cancel-detail-comment-button').addEventListener('click', cancelDetailEdit);
