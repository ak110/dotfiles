// WI詳細の入力欄（本文の編集、回答、ユーザーコメント、採否）と、その書きかけ。 pyfltr: allow-comment
import {markUnedited} from "./common.js";
import {confirmAction} from "./confirm_dialog.js";
import {REFERENCE, createAttachmentInput} from "./wi_attachments.js";
import {EDIT_CONFLICT_RECOVERY, detailRead, failureKey, reloadOpenDetailFromExternalChange} from "./wi_detail.js";
import {syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {answerableEntry, renderDetailView, setDetailMode} from "./wi_detail_view.js";
import {
  answerDraftDetail, answerDraftSaved, answerDraftTarget, bindFieldDraft, commentDraft, decisionDraft, editDraftSaved,
  restoreCommentDraft, restoreDecisionDraft
} from "./wi_drafts.js";
import {api, clearDetailInputFailure, detailFailureMessage, reportFailure, setFieldError, setTextMessage} from "./wi_feedback.js";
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
  reset: () => {
    if (wiState.detailRefreshRequired) return reloadEditFromLatest({discard: true});
    resetEditInput();
    return undefined;
  },
  resume: () => restoreEditDraft()
});

export const answerDraft = bindFieldDraft({
  control: byId('answer-input'), before: byId('answer-row'), attachments: answerAttachments,
  key: () => answerableEntry(wiState.currentEntry) ? answerDraftTarget(wiState.currentEntry).key : '',
  base: () => wiState.currentEntry.thread === true ? wiState.currentEntry.posts?.at(-1)?.id ?? '' : wiState.currentEntry.answer || '',
  changed: answerInputChanged,
  reset: () => {
    resetAnswerInput();
    restoreAnswerDraft();
    syncDetailMutationAvailability();
  },
  resume: () => restoreAnswerDraft()
});

// 書き換え中の投稿だけが参照する添付の名前を返す。エージェントやほかの投稿の添付は含めない。 pyfltr: allow-comment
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

// 開いている入力欄を見分ける値。閲覧中は空。回答欄は`displayEntry`が入力を保つため含めない。 pyfltr: allow-comment
// 採否は保存した結果から送った入力を見分けられないため、メモの内容も含める。 pyfltr: allow-comment
export function openInput() {
  const mode = currentDetailMode();
  if (mode === 'view') return '';
  return mode.startsWith('decide-') ? `${mode}:${byId('decision-note').value}` : mode;
}

// 操作を送った時に開いていた入力欄（`sent`）とは別の入力を始めていれば、その欄を閉じる表示をしない。 pyfltr: allow-comment
export function inputStartedSince(sent) {
  return openInput() !== '' && openInput() !== sent;
}

export function enterEdit() {
  if (!wiState.currentEntry) return;
  resetEditInput();
  setDetailMode('edit');
  restoreEditDraft();
  byId('edit-content').focus();
}

function resetEditInput() {
  byId('edit-content').value = wiState.currentEntry.content;
  editAttachments.reset(wiState.currentEntry);
  editDraft.hide();
}

// 書いた後に項目が変わっていたら、書き始めた内容を元に編集していることにし、最新の内容を読み込むまで保存を止める。 pyfltr: allow-comment
function restoreEditDraft() {
  const entry = wiState.currentEntry;
  const draft = editDraft.read();
  if (!draft) return;
  if (editDraftSaved(entry, draft)) {
    editDraft.forget();
    return;
  }
  editDraft.restore(draft, entry);
  if (draft.base === entry.content) return;
  wiState.currentEntry = {...entry, content: draft.base};
  wiState.detailRefreshRequired = true;
  setDetailMode('edit');
  setTextMessage('detail-alert', '外部で項目が更新されました。' + EDIT_CONFLICT_RECOVERY);
}

// 添付だけが外部で変わって保存を拒否された編集へ、最新の添付を取り込む。 pyfltr: allow-comment
export function refreshEditAttachments(entry) {
  if (!editAttachments.refresh(entry)) return false;
  wiState.currentEntry = {...wiState.currentEntry, attachments: entry.attachments};
  renderDetailView(wiState.currentEntry, byId);
  return true;
}

function editInputChanged() {
  return byId('edit-content').value !== wiState.currentEntry?.content || editAttachments.changed();
}

// 外部の更新で保存を止めた編集を、添付の変更を持ったまま最新の内容から続ける。 pyfltr: allow-comment
export async function reloadEditFromLatest({discard = false} = {}) {
  const entry = wiState.currentEntry;
  if (!entry || byId('edit-panel').hidden) return;
  const {visit} = detailRead;
  const current = () => detailRead.isCurrent(visit) && !byId('edit-panel').hidden;
  if (!discard && byId('edit-content').value !== entry.content) {
    const confirmed = await confirmAction({
      title: '本文の置き換えの確認', text: '入力した本文を最新の内容に置き換えますか？', action: '本文を置き換える', danger: true,
    });
    if (!confirmed || !current()) return;
  }
  let latest;
  try {
    latest = (await api(`/api/entries/${encodeURIComponent(entry.filename)}`)).entry;
  } catch (error) {
    if (current()) reportFailure(detailFailureMessage(error, '最新の内容を読み込めませんでした。 '), {key: failureKey(entry.filename, 'reload-edit'), inputMode: 'edit'});
    return;
  }
  if (!current()) return;
  detailRead.outdate();
  wiState.currentEntry = latest;
  wiState.detailOriginKey = entryKey(latest);
  wiState.detailRefreshRequired = false;
  byId('edit-content').value = latest.content;
  if (discard) editAttachments.reset(latest);
  else editAttachments.load(latest);
  editDraft.hide();
  setTextMessage('detail-alert', '');
  clearDetailInputFailure('edit');
  renderDetailView(latest, byId);
  detailRead.displayed(latest);
  setDetailMode('edit');
  editDraft.store();
  byId('edit-content').focus();
}

// 編集・コメント・採否のモードでは回答欄を隠すが、入力途中の回答は保持しているため、表示状態ではなく回答できる項目かで判定する。 pyfltr: allow-comment
export function answerInputChanged() {
  const answerable = answerableEntry(wiState.currentEntry);
  return answerable && (byId('answer-input').value !== openingAnswer(wiState.currentEntry) || answerAttachments.changed());
}

// 会話形式の回答欄は新しい投稿のために空で開き、書き換え中だけ直す投稿の文を入れる。 pyfltr: allow-comment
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

// 回答欄を開いた時と、書き換えの前後で、その欄の書きかけを戻す。 pyfltr: allow-comment
export function restoreAnswerDraft() {
  const entry = wiState.currentEntry;
  const draft = answerDraft.read();
  if (!draft) return;
  const {post} = answerDraftTarget(entry);
  if (answerDraftSaved(entry, draft, post)) {
    answerDraft.forget();
    // 消せなかった時に同じ書きかけを読み続けないよう、次の書きかけがある時だけ続ける。 pyfltr: allow-comment
    if (answerDraftTarget(entry).post !== post) restoreAnswerDraft();
    return;
  }
  answerDraft.restore(draft, entry, answerDraftDetail(entry, draft, post));
}

// 入力が`entry`に保存済みかを返す。会話形式では、`base`になかった同じ文の自分の投稿があれば保存済みとみなす。 pyfltr: allow-comment
// 応答を失った保存の後に入力を残すと、同じ文を2回投稿させるため。 pyfltr: allow-comment
export function answerSavedIn(entry, base = wiState.currentEntry) {
  const answer = byId('answer-input').value.trim();
  if (entry.thread !== true) return (entry.answer || '') === answer;
  const posts = entry.posts ?? [];
  const editing = wiState.editingPostId;
  if (!answer) return editing !== '' && !posts.some(post => post.id === editing) && !answerAttachments.hasPending();
  const known = new Set((base.posts ?? []).map(post => post.id).filter(id => id !== editing));
  return posts.some(post => post.author === 'user' && post.kind === 'answer' && !known.has(post.id) &&
    post.body.trim() === answer) && answerAttachments.savedIn(entry);
}

export function enterAnswerEdit() {
  const entry = wiState.currentEntry;
  if (!entry || entry.answer_editable !== true || wiState.detailRefreshRequired || pendingDetailButton()) return;
  wiState.editingPostId = entry.posts.at(-1).id;
  resetAnswerInput();
  restoreAnswerDraft();
  setDetailMode('view');
  byId('answer-input').focus();
}

function cancelAnswerEdit() {
  wiState.editingPostId = '';
  resetAnswerInput();
  restoreAnswerDraft();
  setDetailMode('view');
  byId('edit-answer-button')?.focus();
}

export function enterUserComment() {
  if (!wiState.currentEntry || wiState.currentEntry.user_comment_editable !== true) return;
  byId('user-comment-input').value = wiState.currentEntry.user_comment || '';
  setDetailMode('user-comment');
  commentDraft.hide();
  restoreCommentDraft();
  byId('user-comment-input').focus();
}

export function enterDecision(action) {
  if (!wiState.currentEntry || wiState.detailRefreshRequired || !MUTABLE_STATES.has(wiState.currentEntry.state)) return;
  if (action === 'reject' && wiState.currentEntry.kind !== 'awi') return;
  byId('decision-note').value = '';
  setDetailMode(`decide-${action}`);
  decisionDraft.hide();
  restoreDecisionDraft();
  byId('decision-note').focus();
}

// 編集や採否をやめて閲覧へ戻る。書きかけは残るため、その間に届いた更新をここで表示する。 pyfltr: allow-comment
function returnToView() {
  setDetailMode('view');
  if (!wiState.detailRefreshRequired) return;
  setTextMessage('detail-alert', '');
  void reloadOpenDetailFromExternalChange();
}

function cancelDetailEdit() {
  if (!wiState.currentEntry) return;
  const editing = !byId('edit-panel').hidden;
  clearDetailInputFailure(editing ? 'edit' : 'user-comment');
  returnToView();
  const origin = byId(editing ? 'edit-button' : 'user-comment-button');
  if (!editing) byId('detail-more').open = true;
  origin.focus();
}

byId('cancel-decision-button').addEventListener('click', () => {
  const action = byId('decision-panel').dataset.action;
  clearDetailInputFailure(`decide-${action}`);
  returnToView();
  if (action === 'reject') byId('detail-more').open = true;
  byId(`${action}-button`).focus();
});
byId('cancel-answer-edit-button').addEventListener('click', cancelAnswerEdit);
byId('cancel-detail-edit-button').addEventListener('click', cancelDetailEdit);
byId('cancel-detail-comment-button').addEventListener('click', cancelDetailEdit);
