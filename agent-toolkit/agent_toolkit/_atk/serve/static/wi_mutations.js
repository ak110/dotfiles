import {
  MUTABLE_STATES, PROCESSABLE_STATES, TERMINAL_STATES, byId, deleteEntrySnapshot, entryKey, pendingDetailButton, repositoryName, wiState
} from "./wi_state.js";
import {
  api, clearDialogMessages, deliverOperationFailure, deliverOperationMessage, detailFailureMessage,
  dropFailures, firstInvalid, focusBelowAlert, focusWithActions, openDialog, resolveFailure, setFieldError, showToast
} from "./wi_feedback.js";
import {
  DELETE_CONFLICT_MESSAGE, DETAIL_CONFLICT_RECOVERY, DETAIL_REOPEN_RECOVERY, EDIT_CONFLICT_RECOVERY, announceDetail, closeDetailDialog, detailRead,
  displayArrivedEntry, displaySentAnswer, entryButtonForKey, failureKey, invalidateDeleteConfirmation,
  refreshUserCommentMode, reloadOpenDetailFromExternalChange
} from "./wi_detail.js";
import {
  answerAttachments, answerDraft, answerInputChanged, answerSavedIn, editAttachments, editDraft, inputStartedSince,
  openInput, refreshEditAttachments
} from "./wi_detail_inputs.js";
import {
  answerWord, confirmableEntry, setDetailMode
} from "./wi_detail_view.js";
import {AWI_SETTINGS, changedSettings, reportAwaitingReply, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {maskedNotice, maskedSentNotice} from "./wi_attachments.js";
import {commentDraft, decisionDraft} from "./wi_drafts.js";
import {
  loadEntriesAfterChange
} from "./wi_list.js";
import {
  beginOperation, unansweredText
} from "./common.js";
import {
  emptyListTarget, entryStateText, stateLabel
} from "./wi_list_render.js";

const sentFromDetail = () => ({
  filename: wiState.currentEntry.filename, visit: detailRead.visit, input: openInput()
});

function isCurrentMutationDetail({filename, visit}) {
  return byId('detail-dialog').open && wiState.currentEntry?.filename === filename && detailRead.isCurrent(visit);
}

async function readCurrentMutationEntry(sent) {
  if (!isCurrentMutationDetail(sent)) return null;
  try {
    const refreshed = await api(`/api/entries/${encodeURIComponent(sent.filename)}`, {prompt: true});
    return !pendingDetailButton() && isCurrentMutationDetail(sent) && !inputStartedSince(sent.input) ? refreshed.entry : null;
  } catch (_error) {
    return null;
  }
}

async function reloadUserCommentAfterConflict(sent, matchesSaved) {
  const key = sent.filename;
  const entry = await readCurrentMutationEntry(sent);
  if (!entry || byId('user-comment-panel').hidden) return false;
  if (matchesSaved(entry)) {
    await finishDetailMutation(sent, `${key}の入力は保存済みです。`);
    return true;
  }
  if (entry.user_comment_editable !== true) return false;
  refreshUserCommentMode(
    entry,
    `${key}の最新内容を再取得しました。内容を確認して再度保存してください。`
  );
  return true;
}

const settledText = (before, note = '') => entry => (entry.state === before.state
  ? `${before.filename}は、もう確認済みです。` : `${before.filename}は、もう${stateLabel(entry.state)}へ移っています。`) +
  (noteLost(entry, note) ? '書いたメモは保存していません。' : '');

// `_atk/wi/entries.py`の`stamp_result`は、2行目以降を2文字字下げして保存する。採用では、メモの前に別の文が付くことがある。
// pyfltr: allow-comment(連動先)
function noteLost(entry, note) {
  if (note === '') return false;
  const saved = entry.content.slice(entry.content.lastIndexOf('\n- メモ: '));
  const text = note.replace(/\n(?=[^\n])/g, '\n  ');
  return !saved.includes(`- メモ: ${text}`) && !saved.includes(`\n  ${text}`);
}

async function showUnreadUpdate(before, sent, error, {operation, available, done, note = ''}) {
  if (error.payload?.code !== 'edit_conflict') return false;
  const entry = await readCurrentMutationEntry(sent);
  if (!entry) return false;
  const failure = {key: failureKey(sent.filename, operation)};
  const typing = document.activeElement === byId('answer-input');
  if (!done(entry) && (MUTABLE_STATES.has(entry.state) || entry.state === before.state)) {
    const next = available(entry) ? '読んでから、もう一度操作してください。' :
      entry.awaiting_answer === true ? '増えた問いを読んで、回答してください。' : '';
    displayArrivedEntry(entry, {unsent: failure});
    if (note) wiState.returnedDecision = operation.replace('transition-', '');
    deliverOperationMessage(`${sent.filename}は読んだ後に更新されたため、まだ処理していません。最新の内容を表示しました。` +
      `${next}${note && '書いたメモは残っています。'}`, true, [], failure);
  } else {
    displayArrivedEntry(entry);
    deliverOperationMessage(settledText(before, note)(entry), noteLost(entry, note) || !done(entry), [], failure);
  }
  if (!typing) byId('detail-dialog-body').focus({preventScroll: true});
  return true;
}

const CHECK_STATE = '一覧でいまの状態を確かめてから、必要ならもう一度操作してください。';

function reportUnconfirmedSave(key, error, button, failure) {
  if (error.status !== undefined) return false;
  const retry = !button.disabled && !button.hidden
    ? `同じ入力のまま「${button.textContent.trim()}」をもう一度押してください。`
    : '';
  deliverOperationMessage(`${key}の保存結果は未確認です。${retry}リンクから保存内容を確認できます。`, true, [key], failure);
  return true;
}

function mutationFailureRecovery(key, error, reopen = DETAIL_CONFLICT_RECOVERY) {
  const recoveryRequired = error.payload?.code === 'edit_conflict' || wiState.detailRefreshRequired;
  if (!recoveryRequired) return '';
  wiState.detailRefreshRequired = true;
  syncDetailMutationAvailability();
  if (!byId('edit-panel').hidden && error.payload?.code === 'edit_conflict') {
    return (/[。.]$/.test(error.wiReason) ? '' : '。') + EDIT_CONFLICT_RECOVERY;
  }
  return ` ${key}は外部で更新されました。${byId('edit-panel').hidden ? reopen : EDIT_CONFLICT_RECOVERY}`;
}

function failureInDetail({sent, operation, failed, unanswered = '', draft = false}, error) {
  const key = sent.filename;
  if (wiState.detailMutations.get(key)?.operation === operation) return null;
  const unsynced = error.payload?.code === 'sync_incomplete';
  const recovery = draft && !unsynced ? '書きかけは残っています。項目を開き直し、「前回の書きかけを戻す」を押すと続けられます。' : '';
  let pageMessage;
  if (error.status === undefined && error.wiReason !== undefined) {
    pageMessage = (unanswered || `${key}の保存結果は未確認です。${error.wiReason}`) + recovery;
  } else {
    const stop = /[。.]$/.test(error.wiReason ?? error.message) ? '' : '。';
    pageMessage = detailFailureMessage(error, unsynced || error.outcomeUnknown || error.payload?.code === 'git_interrupted' ? `${key}: ` : `${failed} `, stop + recovery);
  }
  const failure = {key: failureKey(key, operation), target: key, pageMessage};
  if (isCurrentMutationDetail(sent)) return failure;
  deliverOperationMessage(pageMessage, true, [key], failure);
  return null;
}

function finishDetailMutation(sent, message, timing = {}) {
  const sameDetail = isCurrentMutationDetail(sent);
  if (sameDetail) closeDetailDialog();
  const reloaded = loadEntriesAfterChange({showLoading: false, timing}).then(() => {
    if (!sameDetail || document.activeElement !== document.body) return;
    (entryButtonForKey(sent.filename) || document.querySelector('.entry-select') || emptyListTarget()).focus();
  });
  if (sameDetail) deliverOperationMessage(message);
  else showToast(message);
  return reloaded;
}

async function runDetailMutation(pendingKey, button, request, successMessage, onSuccess = null, matchesSaved = null, savedText = null) {
  if (pendingDetailButton()) return;
  const operation = beginOperation('wi', `mutation:${pendingKey}`, {trigger: 'click'});
  const sent = sentFromDetail();
  const {filename, visit} = sent;
  wiState.detailMutations.set(filename, {button, operation: pendingKey});
  resolveFailure(failureKey(filename, pendingKey));
  syncDetailMutationAvailability();
  const settle = () => {
    wiState.detailMutations.delete(filename);
    syncDetailMutationAvailability();
  };
  const takeDeferredReload = () => {
    if (wiState.currentEntry?.filename !== filename) return false;
    return detailRead.takePending() || !detailRead.isCurrent(visit);
  };
  let result;
  try {
    result = await request(operation.timing);
  } catch (error) {
    settle();
    if (matchesSaved && (error.status === undefined || error.outcomeUnknown) && isCurrentMutationDetail(sent)) {
      const unconfirmed = {
        ...sent, matchesSaved, onSuccess, savedText, failure: failureKey(filename, pendingKey)
      };
      wiState.unconfirmedDetailSave = unconfirmed;
      if (takeDeferredReload()) {
        await reloadOpenDetailFromExternalChange({timing: operation.timing});
        if (unconfirmed.saved) {
          operation.end('ok');
          return;
        }
      }
    }
    if (error.payload?.code === 'sync_incomplete' &&
        isCurrentMutationDetail(sent)) {
      takeDeferredReload();
      const failure = {
        key: failureKey(filename, pendingKey), pageMessage: detailFailureMessage(error, `${filename}: `)
      };
      if (pendingKey === 'delete') {
        closeDetailDialog();
        deliverOperationFailure(error, failure);
      } else {
        setDetailMode('view');
        deliverOperationFailure(error, failure);
        await reloadOpenDetailFromExternalChange({timing: operation.timing});
      }
      await loadEntriesAfterChange({showLoading: false, timing: operation.timing});
      operation.end('sync-incomplete');
      return;
    }
    if (takeDeferredReload()) {
      await (reloadOpenDetailFromExternalChange({timing: operation.timing}));
    }
    operation.end('error');
    throw error;
  }
  settle();
  if (isCurrentMutationDetail(sent)) detailRead.outdate();
  if (pendingKey === 'delete') dropFailures(failure => failure.key.endsWith(`:${filename}`));
  const reloadDeferred = takeDeferredReload();
  const message = typeof successMessage === 'function' ? successMessage(result) : successMessage;
  if (onSuccess) {
    await onSuccess(message, result);
    operation.end('ok');
    if (reloadDeferred) void reloadOpenDetailFromExternalChange();
    return;
  }
  void finishDetailMutation(sent, message, operation.timing)
    .finally(() => operation.end('ok'));
  if (reloadDeferred) void reloadOpenDetailFromExternalChange();
}

export async function saveEntry() {
  if (!wiState.currentEntry || wiState.detailRefreshRequired) return;
  const sent = sentFromDetail();
  const content = byId('edit-content').value;
  setFieldError(byId('edit-content'), byId('edit-content-error'), content.trim() ? '' : '全文を入力してください。');
  if (firstInvalid([byId('edit-content')])) return;
  const key = entryKey(wiState.currentEntry);
  const path = `/api/entries/${encodeURIComponent(wiState.currentEntry.filename)}`;
  editAttachments.showError('');
  let payload = {content, expected_content: wiState.currentEntry.content};
  try {
    payload = {...payload, ...await editAttachments.payload()};
  } catch (error) {
    editAttachments.showError(error.message);
    return;
  }
  if (!isCurrentMutationDetail(sent) || byId('edit-panel').hidden) return;
  const savedText = entry => `${key}の入力は保存済みです。${maskedSentNotice(entry, payload)}`;
  const changesAttachments = editAttachments.changed();
  const draft = editDraft.sent();
  const matchesSaved = draft.confirm(entry => !byId('edit-panel').hidden && byId('edit-content').value === content &&
    (entry.content === content || entry.content === content + '\n') && editDraft.filesSavedIn(entry));
  clearDialogMessages('detail');
  try {
    await (runDetailMutation('save', byId('save-entry-button'),
      timing => draft.send(() => api(path, {method: 'PUT', body: JSON.stringify(payload), timing})),
    result => `${key}を保存しました。${maskedNotice(result)}`, null, matchesSaved, savedText));
  } catch (error) {
    if (['edit_conflict', 'attachment_conflict'].includes(error.payload?.code) || changesAttachments && error.status === 400) {
      const entry = await readCurrentMutationEntry(sent);
      if (entry && matchesSaved(entry)) {
        await finishDetailMutation(sent, savedText(entry));
        return;
      }
      if (entry && entry.content === payload.expected_content && refreshEditAttachments(entry)) {
        deliverOperationMessage(
          `${key}を保存できませんでした。外部で添付が更新されたため、添付の一覧を最新にしました。入力は残っています。` +
          '添付を確認し、もう一度「保存」を押してください。', true, [], {key: failureKey(key, 'save'), inputMode: 'edit'}
        );
        focusBelowAlert(byId('edit-content'), byId('detail-alert'));
        return;
      }
    }
    const failed = `${key}を保存できませんでした。`;
    const failure = failureInDetail({sent, operation: 'save', failed, draft: true}, error);
    if (!failure) return;
    failure.inputMode = 'edit';
    if (!reportUnconfirmedSave(key, error, byId('save-entry-button'), failure)) {
      const staleRecovery = mutationFailureRecovery(key, error);
      if (error.payload?.code === 'edit_conflict') {
        // 狭い画面でも退避手順まで読めるよう、診断パスは一覧の通知に残す。 pyfltr: allow-comment(判断の理由)
        failure.staleMessage = `${failed} ${error.wiReason}${staleRecovery}`;
      }
      deliverOperationFailure(error, {...failure, prefix: `${failed} `, staleRecovery});
    }
    if (byId('detail-dialog').open && entryKey(wiState.currentEntry) === key) focusBelowAlert(byId('edit-content'), byId('detail-alert'));
  }
}

function shownInOpenDetail(sent, message, show) {
  void loadEntriesAfterChange({showLoading: false});
  if (isCurrentMutationDetail(sent)) return show();
  showToast(message);
  return undefined;
}

export async function saveAnswer() {
  if (!wiState.currentEntry || wiState.detailRefreshRequired || wiState.waitingMovePending || pendingDetailButton()) return;
  let base = wiState.currentEntry;
  const thread = base.thread === true;
  const word = answerWord(base);
  const editing = wiState.editingPostId;
  const clearable = thread ? editing !== '' && !answerAttachments.hasPending() : base.answered;
  const clearing = clearable && !byId('answer-input').value.trim();
  if (thread && answerAttachments.reviewAnswer(clearing)) return;
  if (thread && !clearing) answerAttachments.restoreReferences();
  const answer = byId('answer-input').value;
  setFieldError(byId('answer-input'), byId('answer-input-error'), answer.trim() || clearable ? '' : `${word}を入力してください。`);
  if (firstInvalid([byId('answer-input')])) return;
  const key = entryKey(base);
  const sent = sentFromDetail();
  const payload = {filename: base.filename, answer};
  if (thread) {
    answerAttachments.showError('');
    try {
      Object.assign(payload, {edit_latest: editing !== ''}, await answerAttachments.payload({clear: clearing}));
    } catch (error) {
      answerAttachments.showError(error.message);
      return;
    }
    if (!isCurrentMutationDetail(sent) || wiState.waitingMovePending || pendingDetailButton() ||
        wiState.editingPostId !== editing) return;
    base = wiState.currentEntry;
  }
  const draft = answerDraft.sent();
  const matchesSaved = draft.confirm(entry => (entry.thread === true || entry.answered === Boolean(answer.trim())) &&
    !byId('answer-panel').hidden && byId('answer-input').value === answer && answerSavedIn(entry, base));
  clearDialogMessages('detail');
  const send = timing => draft.send(async () => {
    const request = entry => api('/api/entries/answer', {
      method: 'POST', body: JSON.stringify({...payload, state: entry.state, expected_content: entry.content}), timing
    });
    try {
      return await request(base);
    } catch (error) {
      if (!thread || error.payload?.code !== 'edit_conflict') throw error;
      const latest = (await api(`/api/entries/${encodeURIComponent(key)}`, {timing, prompt: true}).catch(() => { throw error; })).entry;
      const posts = entry => JSON.stringify((entry.posts ?? []).map(post => post.id));
      if (latest.thread !== true || posts(latest) !== posts(base)) throw error;
      return await request(latest);
    }
  });
  const showSent = (message, result) => {
    const entry = result?.entry ?? wiState.currentEntry;
    const notice = maskedSentNotice(entry, payload);
    return shownInOpenDetail(sent, message + notice, () => displaySentAnswer(entry, message, notice));
  };
  try {
    await (runDetailMutation('answer', byId('save-answer-button'), send, result =>
      result.state === 'adopted' ? `${key}の${word}を保存し、採用済みへ移しました。` :
        answer.trim() ? `${key}へ${word}しました。` : `${key}の${word}を削除しました。`,
    showSent, matchesSaved));
  } catch (error) {
    if (['edit_conflict', 'attachment_conflict'].includes(error.payload?.code)) {
      const entry = await readCurrentMutationEntry(sent);
      if (entry && matchesSaved(entry)) {
        showSent(`${key}の入力は保存済みです。`, {entry});
        return;
      }
      if (entry && thread) {
        if (error.payload.code === 'attachment_conflict' && entry.content === base.content) {
          displayArrivedEntry(entry);
          if (!answerAttachments.reviewAnswer(clearing)) answerAttachments.showError(error.wiReason);
        } else displayArrivedEntry(entry, {unsent: {key: failureKey(key, 'answer')}});
        byId('answer-input').focus({preventScroll: true});
        return;
      }
    }
    let recovery = '';
    if (error.status === 400 && payload.attachments) {
      const entry = await readCurrentMutationEntry(sent);
      if (entry?.content === base.content && answerAttachments.refresh(entry)) {
        recovery = ' 添付の名前を付け替えました。もう一度送ってください。';
      }
    }
    const failed = `${key}へ${word}できませんでした。`;
    const failure = failureInDetail({sent, operation: 'answer', failed, draft: true}, error);
    if (!failure) return;
    if (!reportUnconfirmedSave(key, error, byId('save-answer-button'), failure)) {
      deliverOperationFailure(error, {
        ...failure, prefix: `${failed} `, recovery, staleRecovery: recovery || mutationFailureRecovery(key, error)
      });
    }
    if (byId('detail-dialog').open && entryKey(wiState.currentEntry) === key) byId('answer-input').focus();
  } finally {
    syncDetailMutationAvailability();
  }
}

export async function confirmReport() {
  const entry = wiState.currentEntry;
  if (!confirmableEntry(entry) || wiState.detailRefreshRequired ||
      wiState.waitingMovePending || pendingDetailButton()) return;
  if (entry.thread === true && !byId('answer-panel').hidden && answerInputChanged()) {
    setFieldError(byId('answer-input'), byId('answer-input-error'),
      `書いた返信がまだ残っています。先に「${byId('save-answer-button').textContent}」を押すか、入力を消してから確認してください。`);
    byId('answer-input').focus();
    return;
  }
  const key = entryKey(entry);
  const sent = sentFromDetail();
  const replied = entry.unconfirmed_reply === true;
  const payload = replied
    ? {filename: entry.filename, expected_content: entry.content}
    : {filenames: [entry.filename], expected_content: entry.content, ...(entry.state === 'hold' ? {state: 'hold'} : {})};
  clearDialogMessages('detail');
  const showConfirmed = wiState.displayMode !== 'waiting' ? null : message => shownInOpenDetail(sent, message, async () => {
    await reloadOpenDetailFromExternalChange();
    if (!isCurrentMutationDetail(sent)) return;
    announceDetail(message);
    if (openInput() || answerInputChanged()) return;
    const next = byId('waiting-next-button');
    (next.disabled ? byId('detail-dialog-body') : next).focus();
  });
  const confirmed = latest => (!confirmableEntry(latest) || reportAwaitingReply(latest)) &&
    (replied ? latest.posts?.length === entry.posts?.length : latest.state === 'adopted');
  try {
    await (runDetailMutation('confirm-report', byId('confirm-report-button'),
      timing => api(`/api/entries/${replied ? 'confirm-reply' : 'adopt'}`, {method: 'POST', body: JSON.stringify(payload), timing}),
      `${key}を確認済みにしました。`, showConfirmed, confirmed, settledText(entry)));
  } catch (error) {
    if (await showUnreadUpdate(entry, sent, error, {
      operation: 'confirm-report', available: latest => confirmableEntry(latest) && !reportAwaitingReply(latest), done: confirmed
    })) return;
    const failed = `${key}を確認済みにできませんでした。`;
    const unanswered = unansweredText(`${key}を確認済みにできた`, CHECK_STATE);
    const failure = failureInDetail({sent, operation: 'confirm-report', failed, unanswered}, error);
    if (!failure) return;
    deliverOperationFailure(error, {
      ...failure, prefix: `${failed} `, recovery: '', staleRecovery: mutationFailureRecovery(key, error), unanswered
    });
  } finally {
    syncDetailMutationAvailability();
  }
}

export async function saveUserComment() {
  if (!wiState.currentEntry || wiState.detailRefreshRequired || wiState.currentEntry.user_comment_editable !== true) return;
  const input = byId('user-comment-input');
  const comment = input.value;
  setFieldError(input, byId('user-comment-input-error'), '');
  const key = entryKey(wiState.currentEntry);
  const savedMessage = comment.trim() ? `${key}のユーザーコメントを保存しました。` :
    wiState.currentEntry.user_comment == null ? `${key}にはユーザーコメントが無いため、変更していません。` :
      `${key}のユーザーコメントを削除しました。`;
  const sent = sentFromDetail();
  const payload = {
    state: wiState.currentEntry.state,
    filename: wiState.currentEntry.filename,
    comment,
    expected_content: wiState.currentEntry.content
  };
  const draft = commentDraft.sent();
  const matchesSaved = draft.confirm(entry => !byId('user-comment-panel').hidden &&
    input.value === comment && (entry.user_comment ?? '') === comment.trim());
  clearDialogMessages('detail');
  try {
    await (runDetailMutation('user-comment', byId('save-user-comment-button'),
      timing => draft.send(() => api('/api/entries/user-comment', {method: 'POST', body: JSON.stringify(payload), timing})),
    savedMessage, null, matchesSaved));
  } catch (error) {
    if (error.payload?.code === 'edit_conflict' &&
        await (reloadUserCommentAfterConflict(sent, matchesSaved))) return;
    const failed = `${key}のユーザーコメントを保存できませんでした。`;
    const failure = failureInDetail({sent, operation: 'user-comment', failed, draft: true}, error);
    if (!failure) return;
    failure.inputMode = 'user-comment';
    if (!reportUnconfirmedSave(key, error, byId('save-user-comment-button'), failure)) {
      deliverOperationFailure(error, {...failure, prefix: `${failed} `});
    }
    if (byId('detail-dialog').open && entryKey(wiState.currentEntry) === key) focusWithActions(input);
  }
}

export async function transitionDetail(action) {
  if (!wiState.currentEntry || wiState.detailRefreshRequired) return;
  const terminal = TERMINAL_STATES.has(wiState.currentEntry.state);
  const allowed = action === 'unhold' ? wiState.currentEntry.state === 'hold' :
    action === 'return-to-inbox' ? terminal || wiState.currentEntry.state === 'processing' :
      action === 'hold' ? PROCESSABLE_STATES.has(wiState.currentEntry.state) || terminal : MUTABLE_STATES.has(wiState.currentEntry.state);
  if (!allowed || (action === 'reject' && wiState.currentEntry.kind !== 'awi')) return;
  const key = entryKey(wiState.currentEntry);
  const payload = {filenames: [wiState.currentEntry.filename]};
  if (terminal && (action === 'return-to-inbox' || action === 'hold')) payload.state = wiState.currentEntry.state;
  if ((action === 'adopt' || action === 'reject') && wiState.currentEntry.state === 'hold') payload.state = 'hold';
  const note = byId('decision-note').value.trim();
  if (action === 'adopt' || action === 'reject') {
    payload.expected_content = wiState.currentEntry.content;
    if (note) payload.note = note;
  }
  const [completed, refused, attempted, target] = {
    adopt: ['採用しました', '採用できませんでした', '採用できた', 'adopted'],
    reject: ['却下しました', '却下できませんでした', '却下できた', 'rejected'],
    hold: ['保留しました', '保留できませんでした', '保留できた', 'hold'],
    unhold: ['保留解除しました', '保留解除できませんでした', '保留解除できた', 'inbox'],
    'return-to-inbox': ['inboxへ戻しました', 'inboxへ戻せませんでした', 'inboxへ戻せた', 'inbox']
  }[action];
  const operation = `transition-${action}`;
  const entry = wiState.currentEntry;
  const moved = latest => latest.state === target;
  const sent = sentFromDetail();
  const draft = decisionDraft.sent();
  try {
    await (runDetailMutation(operation,
      byId(action === 'adopt' || action === 'reject' ? `confirm-${action}-button` : `${action}-button`),
      timing => draft.send(() => api(`/api/entries/${action}`, {method: 'POST', body: JSON.stringify(payload), timing})),
      `${key}を${completed}。`, null, moved, settledText(entry, payload.note)));
  } catch (error) {
    if (await showUnreadUpdate(entry, sent, error, {
      operation, available: latest => MUTABLE_STATES.has(latest.state), done: moved, note: payload.note
    })) return;
    const failed = `${key}を${refused}。`;
    const unanswered = unansweredText(`${key}を${attempted}`, CHECK_STATE);
    const failure = failureInDetail({sent, operation, failed, unanswered, draft: Boolean(payload.note)}, error);
    if (!failure) return;
    deliverOperationFailure(error, {...failure, prefix: `${failed} `, unanswered, inputMode: `decide-${action}`});
  }
}

const settingText = (key, value) => {
  if (key === 'confirm_plan') return `「方針を確認してから進める」を${value ? 'オン' : 'オフ'}`;
  return `${key}を${key === 'target_repo' ? repositoryName(value, value, wiState.registeredRepos.names) : value}`;
};

export async function changeSettings() {
  const entry = wiState.currentEntry;
  if (!entry || wiState.detailRefreshRequired || entry.kind !== 'awi' || !['inbox', 'hold'].includes(entry.state)) return;
  const changes = changedSettings();
  if (!Object.keys(changes).length) return;
  const sent = sentFromDetail();
  const key = entryKey(entry);
  const button = byId('settings-button');
  const shown = Object.entries(changes).map(change => settingText(...change)).join('、');
  const body = JSON.stringify({...changes, state: entry.state, expected_content: entry.content});
  const path = `/api/entries/${encodeURIComponent(entry.filename)}/settings`;
  try {
    await runDetailMutation('settings', button, timing => api(path, {method: 'POST', body, timing}),
    `${shown}にしました。`, null,
    latest => Object.entries(changes).every(([name, value]) => AWI_SETTINGS[name].saved(latest) === value),
    () => `${key}の変更は、もう保存してあります。`);
  } catch (error) {
    const failed = `${key}を変更できませんでした。`;
    const unanswered = unansweredText(`${key}を変更できた`, CHECK_STATE);
    const failure = failureInDetail({sent, operation: 'settings', failed, unanswered}, error);
    if (!failure) return;
    if (!reportUnconfirmedSave(key, error, button, failure)) {
      deliverOperationFailure(error, {
        ...failure, prefix: '変更できませんでした。 ', recovery: '',
        staleRecovery: mutationFailureRecovery(key, error, DETAIL_REOPEN_RECOVERY)
      });
    }
    // 開き直すまで中の操作は使えない。狭い幅で案内を隠さないように畳み、フォーカスは残る見出しへ移す。
    // pyfltr: allow-comment(判断の理由)
    if (wiState.detailRefreshRequired && isCurrentMutationDetail(sent)) {
      byId('detail-more').open = false;
      byId('detail-more').querySelector('summary').focus();
    }
  }
}

export function openDeleteDialog() {
  if (!wiState.currentEntry) return;
  wiState.deleteDialogEntrySnapshot = deleteEntrySnapshot(wiState.currentEntry);
  clearDialogMessages('delete');
  byId('delete-target').textContent = wiState.currentEntry.filename;
  byId('delete-state').textContent = entryStateText(wiState.currentEntry);
  byId('delete-state').dataset.state = wiState.currentEntry.state;
  const entry = wiState.currentEntry;
  byId('delete-target-repo').textContent = repositoryName(entry.target_repo_id || entry.target_repo, entry.target_repo);
  byId('delete-target-repo').title = wiState.currentEntry.target_repo || '';
  byId('delete-summary').textContent = wiState.currentEntry.summary?.replace(/^#{1,6}\s+/, '') || '—';
  byId('force-delete-row').hidden = wiState.currentEntry.state !== 'processing';
  byId('force-delete-confirmation').checked = false;
  setFieldError(byId('force-delete-confirmation'), byId('delete-error'), '');
  openDialog(byId('delete-dialog'), byId('delete-button'), byId('delete-cancel-button'));
}

export async function deleteEntry(event) {
  event.preventDefault();
  if (!wiState.currentEntry) return;
  const force = byId('force-delete-confirmation').checked;
  if (wiState.currentEntry.state === 'processing' && !force) {
    setFieldError(byId('force-delete-confirmation'), byId('delete-error'), '処理中の項目を削除するには確認が必要です。');
    byId('force-delete-confirmation').focus();
    return;
  }
  const key = entryKey(wiState.currentEntry);
  const payload = {
    filenames: [wiState.currentEntry.filename],
    state: wiState.currentEntry.state,
    expected_content: wiState.currentEntry.content,
    force
  };
  const sent = sentFromDetail();
  clearDialogMessages('delete');
  try {
    await (runDetailMutation('delete', byId('delete-submit-button'),
      timing => api('/api/entries/remove', {method: 'POST', body: JSON.stringify(payload), timing}), `${key}を削除しました。`));
  } catch (error) {
    const failed = `${key}を削除できませんでした。`;
    const unanswered = unansweredText(`${key}を削除できた`, '一覧に残っているか確かめてください。');
    const failure = failureInDetail({sent, operation: 'delete', failed, unanswered}, error);
    if (!failure) return;
    const prefix = `${failed} `;
    if (error.payload?.code === 'edit_conflict') {
      invalidateDeleteConfirmation();
      wiState.detailRefreshRequired = true;
      syncDetailMutationAvailability();
      deliverOperationFailure(error, {...failure, prefix, recovery: '', staleRecovery: ` ${DELETE_CONFLICT_MESSAGE}`});
      byId('detail-dialog-body').focus();
    } else {
      deliverOperationFailure(error, {...failure, prefix, unanswered});
      if (byId('delete-dialog').open) byId('delete-close-button').focus();
    }
  }
}
