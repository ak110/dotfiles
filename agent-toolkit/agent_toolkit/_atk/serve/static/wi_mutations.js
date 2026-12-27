import {
  EDITABLE_STATES, MUTABLE_STATES, PROCESSABLE_STATES, TERMINAL_STATES, byId, deleteEntrySnapshot, entryKey, pendingDetailButton, repositoryName, wiState
} from "./wi_state.js";
import {
  api, clearDialogMessages, deliverOperationFailure, deliverOperationMessage, detailFailureMessage,
  dropFailures, firstInvalid, focusBelowAlert, focusWithActions, openDialog, resolveFailure, setFieldError, setTextMessage, showToast
} from "./wi_feedback.js";
import {
  announceDetail, closeDetailDialog, conflictRecovery, detailRead, displaySentAnswer, entryButtonForKey,
  explainUnavailableAction, failureKey, focusDetail, invalidateDeleteConfirmation, reloadOpenDetailFromExternalChange,
  revealLatestPost, showLatest, showMissingEntry, stopDetail
} from "./wi_detail.js";
import {
  answerAttachments, answerDraft, answerInputChanged, detailInputs, editAttachments, editDraft, inputStartedSince,
  openInput, refreshEditAttachments, resetAnswerInput
} from "./wi_detail_inputs.js";
import {
  answerWord, answerableEntry, confirmableEntry, setDetailMode
} from "./wi_detail_view.js";
import {AWI_SETTINGS, changedSettings, reportAwaitingReply, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {maskedNotice, maskedSentNotice} from "./wi_attachments.js";
import {commentDraft, decisionDraft} from "./wi_drafts.js";
import {
  loadEntriesAfterChange
} from "./wi_list.js";
import {
  PRESS_AGAIN, RESENDING, beginOperation, unansweredText
} from "./common.js";
import {
  emptyListTarget, entryStateText, stateLabel
} from "./wi_list_render.js";
import {askWrite} from "./write_request.js";

const sentFromDetail = () => ({
  filename: wiState.currentEntry.filename, entry: wiState.currentEntry, visit: detailRead.visit, opened: openInput()
});

function isCurrentMutationDetail({filename, visit}) {
  return byId('detail-dialog').open && wiState.currentEntry?.filename === filename && detailRead.isCurrent(visit);
}

async function readLatest({filename}) {
  try {
    return await api(`/api/entries/${encodeURIComponent(filename)}`, {prompt: true});
  } catch (error) {
    return {missing: error.status === 404};
  }
}

const repliedPost = entry => entry.posts?.findLast(post => post.author === 'agent')?.id;

// 操作ごとに違うのは、`submitDetailMutation`へ渡す値だけである。`typed`は書いた内容を持つ欄、`available`は最新の内容でも同じ操作を
// 続けられるか、`moved`はほかで同じ結果になっているか。最新の内容の描き直しと停止は、更新の通知と同じ`showLatest`が決める。
// pyfltr: allow-comment(判断の理由)
function reportDetailFailure(mutation, error) {
  const {sent, operation, action, typed, button, available} = mutation;
  const key = sent.filename;
  const code = error.payload?.code;
  const {entry: latest, missing = false} = error.latest ?? {};
  const failure = {key: failureKey(key, operation), inputMode: mutation.inputMode};
  const refused = `${action}ませんでした。`;
  const closed = !isCurrentMutationDetail(sent);
  const usable = !closed && !pendingDetailButton();
  const changed = code === 'edit_conflict' || Boolean(latest) && latest.content !== sent.entry.content;
  if (usable && missing) {
    showMissingEntry();
    focusAfterFailure(mutation);
    return;
  }
  if (usable && latest?.content === sent.entry.content && mutation.refreshAttachments?.(latest)) {
    deliverOperationMessage(`${refused}外部で添付が更新されたため、添付の一覧を最新にしました。入力は残っています。` +
      `添付を確認し、もう一度「${button.textContent.trim()}」を押してください。`, true, [], failure);
    focusAfterFailure(mutation);
    return;
  }
  if (usable && changed) invalidateDeleteConfirmation();
  if (usable && changed && latest && showUnreadUpdate(mutation, latest, error, failure)) return;
  if (wiState.detailMutations.get(key)?.operation === operation) return;
  if (missing) error.wiReason = 'ほかで削除されています。';
  else if (latest && latest.state !== sent.entry.state) error.wiReason = `ほかで${stateLabel(latest.state)}へ移っています。`;
  const unknown = error.status === undefined && error.wiReason !== undefined;
  const reason = error.wiReason ?? error.message;
  const stop = /[。.]$/.test(reason) ? '' : '。';
  const draft = !typed || code === 'sync_incomplete' || missing || latest && !available(latest) ? '' :
    '書きかけは残っています。項目を開き直し、「前回の書きかけを戻す」を押すと' +
      (changed && mutation.inputMode === 'edit' ? '読めます。本文を控えて最新の内容を読み込み、入れ直してください。' : '続けられます。');
  const prefix = code === 'sync_incomplete' || error.outcomeUnknown || code === 'git_interrupted' ? `${key}: ` : `${refused} `;
  const pageMessage = unknown ? unansweredText(`${action}た`, PRESS_AGAIN) + draft :
    detailFailureMessage(error, prefix, stop + draft);
  Object.assign(failure, {target: key, pageMessage});
  if (closed) {
    deliverOperationMessage(pageMessage, true, [key], failure);
    return;
  }
  if (usable && changed && (latest || wiState.currentEntry.content === sent.entry.content)) stopDetail();
  if (unknown) {
    deliverOperationMessage(unansweredText(`${action}た`, (typed ? '入力は残っています。' : '') + PRESS_AGAIN), true, [key], {...failure, unanswered: true});
  } else {
    // 狭い画面でも退避の手順まで読めるよう、止めた時の診断パスは一覧の通知にだけ残す。 pyfltr: allow-comment(判断の理由)
    if (wiState.detailRefreshRequired) failure.staleMessage = `${prefix}${reason}${stop}` +
      (typed && latest && !available(latest) ? '入力は残っています。必要なら控えてください。' : conflictRecovery(typed));
    deliverOperationFailure(error, {prefix: `${refused} `, ...failure});
  }
  focusAfterFailure(mutation);
}

function showUnreadUpdate(mutation, latest, error, failure) {
  const {sent: {filename, entry: before}, typed, available, moved = () => false} = mutation;
  const done = moved(latest);
  const settled = done || !available(latest) && latest.state !== before.state && !MUTABLE_STATES.has(latest.state);
  const unsaved = typed && error.payload.note_saved !== true;
  const {kept, guidance} = showLatest(latest, {keep: !settled || unsaved});
  if (kept) return false;
  setTextMessage('detail-alert', '');
  if (settled) {
    deliverOperationMessage(`${filename}は、もう${latest.state === before.state ? mutation.settled : `${stateLabel(latest.state)}へ移っています`}。` +
      (unsaved ? '書いた内容は保存していません。必要なら、欄から控えてください。' : ''), unsaved || !done, [], failure);
  } else {
    const next = guidance || (available(latest) ? '読んでから、もう一度操作してください。' :
      latest.awaiting_answer === true ? '増えた問いを読んで、回答してください。' :
        latest.state === before.state ? '' : `${stateLabel(latest.state)}へ移動したため、この操作はできません。`);
    deliverOperationMessage(`${filename}は読んだ後に更新されたため、まだ処理していません。最新の内容を表示しました。${next}` +
      (typed && !guidance ? '書いた内容は残っています。' : ''), true, [], failure);
  }
  revealLatestPost();
  focusAfterFailure(mutation, {reads: true});
  return true;
}

function focusAfterFailure({sent, typed, focus = focusWithActions}, {reads = false} = {}) {
  if (!isCurrentMutationDetail(sent) || inputStartedSince(sent.opened)) return;
  if (typed?.checkVisibility()) focus(typed);
  else if (!document.activeElement?.matches('textarea')) focusDetail(reads ? null : document.activeElement);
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

// 更新が届いた時に、使い切った書き込みの答えをサーバーの控えへ尋ね、元の応答と同じ処理へ通す。
// ボタンを押し直す方式は、一覧の読み直しで状態が先に変わると送信前に止まり、再起動の後には新しい操作として実行しうる。
// pyfltr: allow-comment(判断の理由)
export async function settleUnansweredMutation() {
  const waiting = wiState.unansweredMutation;
  const usable = () => wiState.unansweredMutation === waiting && !pendingDetailButton();
  if (!waiting || waiting.asking || !usable()) return null;
  waiting.asking = true;
  const answer = await askWrite(waiting.write).catch(() => undefined);
  waiting.asking = false;
  if (!usable()) return null;
  if (answer) {
    await waiting.settle(answer);
    return null;
  }
  if (answer === null) wiState.unansweredMutation = null;
  return () => {
    // 詳細を閉じた後の知らせは、書きかけの戻し方も示しているため、そのまま残す。 pyfltr: allow-comment(判断の理由)
    if (pendingDetailButton() || !isCurrentMutationDetail(waiting.sent)) return;
    const message = unansweredText(waiting.attempted, '今の内容を確かめ、反映されていなければもう一度操作してください。');
    deliverOperationMessage(message, true, [], {
      key: waiting.key, target: waiting.sent.filename, pageMessage: message, unanswered: true
    });
  };
}

async function submitDetailMutation(mutation) {
  const {operation, sent, action} = mutation;
  const input = detailInputs();
  const attempt = async answer => {
    try {
      await runDetailMutation(mutation, {answer, input});
    } catch (error) {
      if (error.write) {
        wiState.unansweredMutation = {
          sent, attempted: `${action}た`, write: error.write, key: failureKey(sent.filename, operation), settle: attempt
        };
      }
      reportDetailFailure(mutation, error);
      if (error.reloadDeferred || error.write && !isCurrentMutationDetail(sent)) await reloadOpenDetailFromExternalChange();
    } finally {
      syncDetailMutationAvailability();
    }
  };
  if (!pendingDetailButton()) await attempt();
}

function showResending(sent) {
  if (!isCurrentMutationDetail(sent)) return;
  setTextMessage(byId('delete-dialog').open ? 'delete-status' : 'detail-status', RESENDING, {tone: 'warning'});
}

function hideResending() {
  for (const id of ['detail-status', 'delete-status']) {
    if (wiState.dialogMessages.get(id)?.message === RESENDING) setTextMessage(id, '');
  }
}

async function runDetailMutation({operation: pendingKey, button, request, message: successMessage, onSuccess, sent}, {answer, input}) {
  const operation = beginOperation('wi', `mutation:${pendingKey}`, {trigger: 'click'});
  const {filename, visit} = sent;
  if (!answer) wiState.detailMutations.set(filename, {button, operation: pendingKey});
  resolveFailure(failureKey(filename, pendingKey));
  if (wiState.unansweredMutation?.sent.filename === filename) wiState.unansweredMutation = null;
  operation.timing.answer = answer;
  operation.timing.onResend = () => showResending(sent);
  syncDetailMutationAvailability();
  const settle = () => {
    if (!answer) wiState.detailMutations.delete(filename);
    hideResending();
    syncDetailMutationAvailability();
  };
  const takeDeferredReload = () => {
    if (wiState.currentEntry?.filename !== filename) return false;
    return detailRead.takePending() || !detailRead.isCurrent(visit);
  };
  // 答えを尋ねている間は入力を止めない。後から書いた入力は、結果を示しても閉じずに残す。 pyfltr: allow-comment(判断の理由)
  const typedLater = () => answer && pendingKey !== 'delete' && isCurrentMutationDetail(sent) && detailInputs() !== input;
  let result;
  try {
    result = await request(operation.timing);
  } catch (error) {
    // 最新の内容は、操作を止めたまま読む。先に戻すと、読む間の更新の通知や入力が、案内と停止の判断より先に進む。
    // pyfltr: allow-comment(判断の理由)
    let deferred = false;
    if ([400, 404, 409].includes(error.status)) {
      deferred = takeDeferredReload();
      error.latest = await readLatest(sent);
    }
    settle();
    if (error.payload?.code === 'sync_incomplete' &&
        isCurrentMutationDetail(sent)) {
      takeDeferredReload();
      const failure = {
        key: failureKey(filename, pendingKey), pageMessage: detailFailureMessage(error, `${filename}: `)
      };
      if (pendingKey === 'delete') {
        closeDetailDialog();
        deliverOperationFailure(error, failure);
      } else if (typedLater()) deliverOperationFailure(error, failure);
      else {
        if (pendingKey === 'answer') resetAnswerInput();
        setDetailMode('view');
        deliverOperationFailure(error, failure);
        await reloadOpenDetailFromExternalChange({timing: operation.timing});
        if (isCurrentMutationDetail(sent)) focusDetail(document.activeElement);
      }
      await loadEntriesAfterChange({showLoading: false, timing: operation.timing});
      operation.end('sync-incomplete');
      return;
    }
    if (error.write || error.latest) error.reloadDeferred = takeDeferredReload() || deferred && !error.latest?.entry;
    else if (takeDeferredReload()) {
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
  if (typedLater()) {
    deliverOperationMessage(message);
    void loadEntriesAfterChange({showLoading: false, timing: operation.timing});
    operation.end('ok');
    return;
  }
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
  const draft = editDraft.sent();
  clearDialogMessages('detail');
  await submitDetailMutation({
    operation: 'save', sent, action: `${key}を保存でき`,
    button: byId('save-entry-button'), typed: byId('edit-content'), inputMode: 'edit',
    focus: field => focusBelowAlert(field, byId('detail-alert')),
    request: timing => draft.send(() => api(path, {method: 'PUT', body: JSON.stringify(payload), timing})),
    message: result => `${key}を保存しました。${maskedNotice(result)}`,
    available: ({state}) => EDITABLE_STATES.has(state), refreshAttachments: refreshEditAttachments
  });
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
    base = sent.entry = wiState.currentEntry;
  }
  const draft = answerDraft.sent();
  clearDialogMessages('detail');
  const send = timing => draft.send(async () => {
    const request = entry => api('/api/entries/answer', {
      method: 'POST', body: JSON.stringify({...payload, state: entry.state, expected_content: entry.content}), timing,
      context: repliedPost(entry)
    });
    try {
      return await request(base);
    } catch (error) {
      if (timing.answer || !thread || error.payload?.code !== 'edit_conflict') throw error;
      const latest = (await api(`/api/entries/${encodeURIComponent(key)}`, {timing, prompt: true}).catch(() => { throw error; })).entry;
      const posts = entry => JSON.stringify((entry.posts ?? []).map(post => post.id));
      if (latest.thread !== true || posts(latest) !== posts(base)) throw error;
      return await request(latest);
    }
  });
  const showSent = (message, result) => {
    // 送り直しの応答は、保存した時の内容である。その後に届いた投稿を隠さない。 pyfltr: allow-comment(判断の理由)
    const entry = answer.trim() && (result.entry.posts?.length ?? 0) < (wiState.currentEntry?.posts?.length ?? 0) &&
      wiState.currentEntry.filename === key ? wiState.currentEntry : result.entry;
    const notice = maskedSentNotice(entry, payload);
    return shownInOpenDetail(sent, message + notice, () => displaySentAnswer(entry, message, notice));
  };
  await submitDetailMutation({
    operation: 'answer', sent, action: `${key}へ${word}でき`,
    button: byId('save-answer-button'), typed: byId('answer-input'),
    request: send,
    message: result =>
      result.state === 'adopted' ? `${key}の${word}を保存し、採用済みへ移しました。` :
        answer.trim() ? `${key}へ${word}しました。` : `${key}の${word}を削除しました。`,
    onSuccess: showSent,
    available: answerableEntry,
    refreshAttachments: entry => {
      const refreshed = answerAttachments.refresh(entry);
      return answerAttachments.reviewAnswer(clearing) || refreshed;
    }
  });
}

export async function confirmReport() {
  const entry = wiState.currentEntry;
  if (!entry || wiState.detailRefreshRequired || wiState.waitingMovePending || pendingDetailButton()) return;
  if (!confirmableEntry(entry)) return explainUnavailableAction();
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
  const available = latest => confirmableEntry(latest) && !reportAwaitingReply(latest);
  await submitDetailMutation({
    operation: 'confirm-report', sent, action: `${key}を確認済みにでき`,
    button: byId('confirm-report-button'),
    request: timing => api(`/api/entries/${replied ? 'confirm-reply' : 'adopt'}`, {
      method: 'POST', body: JSON.stringify(payload), timing, context: repliedPost(entry)
    }),
    message: `${key}を確認済みにしました。`,
    onSuccess: showConfirmed,
    available, settled: '確認済みです',
    moved: latest => !available(latest) && (replied ? latest.posts?.length === entry.posts?.length : latest.state === 'adopted')
  });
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
  clearDialogMessages('detail');
  await submitDetailMutation({
    operation: 'user-comment', sent, action: `${key}のユーザーコメントを保存でき`,
    button: byId('save-user-comment-button'), typed: input, inputMode: 'user-comment',
    request: timing => draft.send(() => api('/api/entries/user-comment', {method: 'POST', body: JSON.stringify(payload), timing})),
    message: savedMessage,
    available: latest => latest.user_comment_editable === true
  });
}

export async function transitionDetail(action) {
  if (!wiState.currentEntry || wiState.detailRefreshRequired) return;
  const terminal = TERMINAL_STATES.has(wiState.currentEntry.state);
  const deciding = action === 'adopt' || action === 'reject';
  const available = ({state}) => action === 'unhold' ? state === 'hold' :
    action === 'return-to-inbox' ? TERMINAL_STATES.has(state) || state === 'processing' :
      action === 'hold' ? PROCESSABLE_STATES.has(state) || TERMINAL_STATES.has(state) : MUTABLE_STATES.has(state);
  if (action === 'reject' && wiState.currentEntry.kind !== 'awi') return;
  if (!available(wiState.currentEntry)) return explainUnavailableAction();
  const key = entryKey(wiState.currentEntry);
  const payload = {filenames: [wiState.currentEntry.filename]};
  if (terminal && !deciding) payload.state = wiState.currentEntry.state;
  if (deciding && wiState.currentEntry.state === 'hold') payload.state = 'hold';
  const note = deciding ? byId('decision-note').value.trim() : '';
  if (deciding) payload.expected_content = wiState.currentEntry.content;
  if (note) payload.note = note;
  const [completed, possible, target] = {
    adopt: ['採用しました', '採用でき', 'adopted'],
    reject: ['却下しました', '却下でき', 'rejected'],
    hold: ['保留しました', '保留でき', 'hold'],
    unhold: ['保留解除しました', '保留解除でき', 'inbox'],
    'return-to-inbox': ['inboxへ戻しました', 'inboxへ戻せ', 'inbox']
  }[action];
  const draft = decisionDraft.sent();
  await submitDetailMutation({
    operation: `transition-${action}`, sent: sentFromDetail(), action: `${key}を${possible}`,
    button: byId(deciding ? `confirm-${action}-button` : `${action}-button`),
    typed: note ? byId('decision-note') : null, inputMode: `decide-${action}`,
    request: timing => draft.send(() => api(`/api/entries/${action}`, {method: 'POST', body: JSON.stringify(payload), timing})),
    message: `${key}を${completed}。`,
    available,
    moved: ({state}) => state === target
  });
}

const settingText = (key, value) => {
  if (key === 'confirm_plan') return `「方針を確認してから進める」を${value ? 'オン' : 'オフ'}`;
  return `${key}を${key === 'target_repo' ? repositoryName(value, value, wiState.registeredRepos.names) : value}`;
};

export async function changeSettings() {
  const entry = wiState.currentEntry;
  if (!entry || wiState.detailRefreshRequired || entry.kind !== 'awi') return;
  const available = ({state}) => ['inbox', 'hold'].includes(state);
  if (!available(entry)) return explainUnavailableAction();
  const changes = changedSettings();
  if (!Object.keys(changes).length) return;
  const key = entryKey(entry);
  const shown = Object.entries(changes).map(change => settingText(...change)).join('、');
  const body = JSON.stringify({...changes, state: entry.state, expected_content: entry.content});
  const path = `/api/entries/${encodeURIComponent(entry.filename)}/settings`;
  await submitDetailMutation({
    operation: 'settings', sent: sentFromDetail(), action: `${key}を変更でき`,
    button: byId('settings-button'),
    request: timing => api(path, {method: 'POST', body, timing}),
    message: `${shown}にしました。`,
    available, settled: '同じ設定に変わっています',
    moved: latest => Object.entries(changes).every(([name, chosen]) => AWI_SETTINGS[name].saved(latest) === chosen)
  });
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
  clearDialogMessages('delete');
  await submitDetailMutation({
    operation: 'delete', sent: sentFromDetail(), action: `${key}を削除でき`,
    button: byId('delete-submit-button'),
    request: timing => api('/api/entries/remove', {method: 'POST', body: JSON.stringify(payload), timing}),
    message: `${key}を削除しました。`,
    available: () => true
  });
}
