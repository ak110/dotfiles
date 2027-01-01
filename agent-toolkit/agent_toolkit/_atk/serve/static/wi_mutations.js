import {
  EDITABLE_STATES, MUTABLE_STATES, PROCESSABLE_STATES, SETTABLE_STATES, TERMINAL_STATES, byId, deleteEntrySnapshot, entryKey, pendingDetailButton, repositoryName, wiState
} from "./wi_state.js";
import {
  api, clearDialogMessages, deliverFailureMessage, deliverOperationFailure, detailFailureMessage,
  dropFailures, firstInvalid, focusBelowAlert, focusWithActions, openDialog, resolveFailure, revealAlert, setFieldError, setTextMessage
} from "./wi_feedback.js";
import {
  announceDetail, closeDetailDialog, detailRead, displayRated, displaySentAnswer, entryButtonForKey,
  explainUnavailableAction, failureKey, focusDetail, invalidateDeleteConfirmation, reloadOpenDetailFromExternalChange,
  receiveLatest, revealLatestPost, showMissingEntry
} from "./wi_detail.js";
import {
  answerAttachments, answerDraft, answerInputChanged, detailInputs, editAttachments, editDraft, inputStartedSince,
  openInput, refreshEditAttachments, resetAnswerInput
} from "./wi_detail_inputs.js";
import {
  answerWord, answerableEntry, confirmableEntry, setDetailMode
} from "./wi_detail_view.js";
import {AWI_SETTINGS, changedSettings, reportAwaitingReply, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {detailResult, judgeDetail, retireDetailResult, settingText, settledBy} from "./wi_detail_standing.js";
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
import {clearSuccess, notifySuccess} from "./notice.js";
import {askWrite, forgetWrite, isUnanswered} from "./write_request.js";

// `doubtful`は、前に送った操作の結果が分からないまま送るか。 pyfltr: allow-comment(判断の理由)
const sentFromDetail = () => ({
  filename: wiState.currentEntry.filename, entry: wiState.currentEntry, visit: detailRead.visit, opened: openInput(),
  doubtful: isUnanswered(wiState.currentEntry.filename) || detailResult()?.result.uncertain === true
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

const outcomeUnknown = error => Boolean(error.write || error.outcomeUnknown || error.payload?.code === 'git_interrupted');

// 操作ごとに違うのは、`submitDetailMutation`へ渡す値だけである。`typed`は書いた内容を持つ欄、`available`は最新の内容でも同じ操作を
// 続けられるか、`moved`はほかで同じ結果になっているか。失敗した後の案内と停止は、更新の通知と同じ`judgeDetail`が決める。
// pyfltr: allow-comment(判断の理由)
function reportDetailFailure(mutation, error) {
  const {sent, operation, action, typed, button, available} = mutation;
  const key = sent.filename;
  const code = error.payload?.code;
  const {entry: latest, missing = false} = error.latest ?? {};
  const refused = `${action}ませんでした。`;
  const closed = !isCurrentMutationDetail(sent);
  const usable = !closed && !pendingDetailButton();
  const changed = code === 'edit_conflict' || Boolean(latest) && latest.content !== sent.entry.content;
  const elsewhere = missing ? 'ほかで削除されています。' :
    latest && latest.state !== sent.entry.state ? `ほかで${stateLabel(latest.state)}へ移っています。` : undefined;
  if (elsewhere) error.wiReason = elsewhere;
  const reason = error.wiReason ?? error.message;
  const stop = /[。.]$/.test(reason) ? '' : '。';
  const uncertain = outcomeUnknown(error);
  const gone = Boolean(elsewhere) && !uncertain;
  const draft = !typed || code === 'sync_incomplete' || missing || latest && !available(latest) ? '' :
    '書きかけは残っています。項目を開き直し、「前回の書きかけを戻す」を押すと' +
      (changed && mutation.inputMode === 'edit' ? '読めます。本文を控えて最新の内容を読み込み、入れ直してください。' : '続けられます。');
  const unknown = error.status === undefined && error.wiReason !== undefined;
  const page = unknown ? unansweredText(`${action}た`, PRESS_AGAIN) + draft :
    detailFailureMessage(error, code === 'sync_incomplete' || uncertain ? `${key}: ` : `${refused} `, stop + draft);
  const result = {operation: mutation.operation, available, moved: mutation.moved, settled: mutation.settled, before: sent.entry, uncertain, page};
  if (usable && !missing && latest?.content === sent.entry.content && mutation.refreshAttachments?.(latest)) {
    const fact = `${refused}外部で添付が更新されました。`;
    showResult(mutation, {
      ...result, fact, text: `${fact}添付の一覧を最新にしました。入力は残っています。` +
        `添付を確認し、もう一度「${button.textContent.trim()}」を押してください。`
    });
    focusAfterFailure(mutation);
    return;
  }
  if (usable && (missing || changed)) {
    Object.assign(result, {
      kind: 'conflict', saved: error.payload?.note_saved === true, fact: `${refused} ${reason}${stop}`, uncertain: sent.doubtful,
      gone: gone && !sent.doubtful
    });
    invalidateDeleteConfirmation();
    if (missing) showMissingEntry();
    else if (latest) receiveLatest(latest, {keep: !settledBy(result, latest) || Boolean(typed) && !result.saved});
    else if (wiState.currentEntry.content === sent.entry.content) wiState.detailLatest = {...wiState.detailLatest, unread: true};
    if (!isCurrentMutationDetail(sent)) return;
    showResult(mutation, result);
    if (latest) revealLatestPost();
    focusAfterFailure(mutation, {reads: true});
    return;
  }
  if (wiState.detailMutations.get(key)?.operation === operation) return;
  if (closed) {
    deliverFailureMessage(page, {filenames: [key], key: failureKey(key, operation), inputMode: mutation.inputMode, target: key, pageMessage: page});
    return;
  }
  const refusal = uncertain ? '' : `${refused} `;
  showResult(mutation, unknown ? {
    ...result, kind: 'lost', uncertain: true, fact: unansweredText(`${action}た`, ''),
    text: unansweredText(`${action}た`, (typed ? '入力は残っています。' : '') + PRESS_AGAIN)
  } : {...result, gone, fact: gone ? refused : `${refusal}${error.payload?.error ?? reason}`.replace(/[。.]?$/, '。'), text: detailFailureMessage(error, refusal)});
  focusAfterFailure(mutation);
}

function showResult({sent: {filename}, operation, inputMode, typed}, result) {
  retireDetailResult({unseen: true});
  deliverFailureMessage(filename, {
    filenames: result.kind === 'lost' ? [filename] : [], key: failureKey(filename, operation), inputMode, target: filename, result: {...result, inputMode, typed: Boolean(typed), setting: operation === 'settings'}
  });
  judgeDetail();
  revealAlert(byId('detail-alert'));
}

function focusAfterFailure({sent, typed, focus = focusWithActions}, {reads = false} = {}) {
  if (!isCurrentMutationDetail(sent) || inputStartedSince(sent.opened)) return;
  if (typed?.checkVisibility()) focus(typed);
  else if (!document.activeElement?.matches('textarea')) focusDetail(reads ? null : document.activeElement);
}

function finishDetailMutation(sent, notice, timing = {}) {
  const sameDetail = isCurrentMutationDetail(sent);
  if (sameDetail) closeDetailDialog();
  const reloaded = loadEntriesAfterChange({showLoading: false, timing}).then(() => {
    if (!sameDetail || document.activeElement !== document.body) return;
    (entryButtonForKey(sent.filename) || document.querySelector('.entry-select') || emptyListTarget()).focus();
  });
  notifySuccess(notice);
  return reloaded;
}

// 更新が届いた時に、使い切った書き込みの答えをサーバーの控えへ尋ね、元の応答と同じ処理へ通す。
// ボタンを押し直す方式は、一覧の読み直しで状態が先に変わると送信前に止まり、再起動の後には新しい操作として実行しうる。
// pyfltr: allow-comment(判断の理由)
export async function settleUnansweredMutation() {
  const waiting = wiState.unansweredMutation;
  const usable = () => wiState.unansweredMutation === waiting && !pendingDetailButton();
  if (!waiting || waiting.asking || !usable()) return;
  waiting.asking = true;
  const answer = await askWrite(waiting.write).catch(() => undefined);
  waiting.asking = false;
  if (!usable()) return;
  if (answer) {
    forgetWrite(waiting.write);
    await waiting.settle(answer);
  }
  if (answer !== null) return;
  wiState.unansweredMutation = null;
  const shown = isCurrentMutationDetail(waiting.sent) && detailResult();
  if (shown) shown.result.checked = true;
}

// 添付を読む間に別の操作が始まると、読み終えた保存を送れない。
// 読む間に詳細を閉じても送れるように、欄が空になる前の値を`capture`で控える。 pyfltr: allow-comment(判断の理由)
async function readAttachments({filename}, {button, operation, action, inputMode, attachments, options, capture}) {
  let left;
  attachments.showError('');
  wiState.detailMutations.set(filename, {button, operation, preparing: true, leave: () => { left ??= capture(); }});
  syncDetailMutationAvailability();
  try {
    const files = await attachments.payload(options);
    return {files, ...left ?? capture()};
  } catch (error) {
    if (left) {
      // 添付の名前は、開き直して送り直すと欄のそばに出る。狭い幅でも読み切れる長さにする。 pyfltr: allow-comment(判断の理由)
      const message = `添付を読めず、${action}ませんでした。開き直して書きかけを戻し、添付し直してください。`;
      deliverFailureMessage(message, {
        filenames: [filename], key: failureKey(filename, operation), inputMode, target: filename, pageMessage: message
      });
    } else attachments.showError(error.message);
    return null;
  } finally {
    wiState.detailMutations.delete(filename);
    syncDetailMutationAvailability();
  }
}

async function submitDetailMutation(mutation) {
  const {sent} = mutation;
  const input = detailInputs();
  const attempt = async answer => {
    try {
      await runDetailMutation(mutation, {answer, input});
    } catch (error) {
      if (error.write) {
        wiState.unansweredMutation = {sent, write: error.write, settle: attempt};
      }
      reportDetailFailure(mutation, error);
      if (error.reloadDeferred || error.write && !isCurrentMutationDetail(sent)) await reloadOpenDetailFromExternalChange();
    } finally {
      syncDetailMutationAvailability();
    }
  };
  if (!wiState.detailMutations.has(sent.filename)) await attempt();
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

async function runDetailMutation(mutation, {answer, input}) {
  const {operation: pendingKey, button, request, message: successMessage, warning = () => '', onSuccess, sent} = mutation;
  const operation = beginOperation('wi', `mutation:${pendingKey}`, {trigger: 'click'});
  const {filename, visit} = sent;
  if (!answer) {
    wiState.detailMutations.set(filename, {button, operation: pendingKey});
    if (isCurrentMutationDetail(sent)) retireDetailResult();
  }
  resolveFailure(failureKey(filename, pendingKey));
  clearSuccess(filename);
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
    if (pendingKey === 'settings' && isCurrentMutationDetail(sent)) wiState.detailChosenSent = sent.doubtful || outcomeUnknown(error);
    // 最新の内容は、操作を止めたまま読む。先に戻すと、読む間の更新の通知や入力が、案内と停止の判断より先に進む。
    // pyfltr: allow-comment(判断の理由)
    if ([400, 404, 409].includes(error.status)) error.latest = await readLatest(sent);
    settle();
    if (error.payload?.code === 'sync_incomplete' &&
        isCurrentMutationDetail(sent)) {
      takeDeferredReload();
      const page = detailFailureMessage(error, `${filename}: `);
      const text = detailFailureMessage(error);
      const unsynced = {page, text, fact: text, available: () => true, before: sent.entry, saved: true};
      if (pendingKey === 'delete') {
        closeDetailDialog();
        deliverOperationFailure(error, {key: failureKey(filename, pendingKey), pageMessage: page});
      } else if (typedLater()) showResult(mutation, unsynced);
      else {
        if (pendingKey === 'answer') resetAnswerInput();
        setDetailMode('view');
        showResult(mutation, unsynced);
        await reloadOpenDetailFromExternalChange({timing: operation.timing});
        if (isCurrentMutationDetail(sent)) focusDetail(document.activeElement);
      }
      await loadEntriesAfterChange({showLoading: false, timing: operation.timing});
      operation.end('sync-incomplete');
      return;
    }
    if (error.write || error.latest) error.reloadDeferred = takeDeferredReload();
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
  const notice = {key: filename, name: filename, message, warning: warning(result)};
  if (typedLater()) {
    notifySuccess(notice);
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
  void finishDetailMutation(sent, notice, operation.timing)
    .finally(() => operation.end('ok'));
  if (reloadDeferred) void reloadOpenDetailFromExternalChange();
}

export async function saveEntry() {
  if (!wiState.currentEntry || wiState.detailRefreshRequired || pendingDetailButton()) return;
  const button = byId('save-entry-button');
  const sent = sentFromDetail();
  const content = byId('edit-content').value;
  setFieldError(byId('edit-content'), byId('edit-content-error'), content.trim() ? '' : '全文を入力してください。');
  if (firstInvalid([byId('edit-content')])) return;
  const key = entryKey(wiState.currentEntry);
  const path = `/api/entries/${encodeURIComponent(wiState.currentEntry.filename)}`;
  const payload = {content, expected_content: wiState.currentEntry.content};
  const prepared = editDraft.prepareSave(payload);
  const target = {operation: 'save', action: `${key}を保存でき`, button, inputMode: 'edit'};
  const read = await readAttachments(sent, {...target, attachments: editAttachments, capture: () => ({draft: prepared()})});
  if (!read) return;
  const {files, draft} = read;
  Object.assign(payload, files);
  if (isCurrentMutationDetail(sent)) clearDialogMessages('detail');
  await submitDetailMutation({
    ...target, sent, typed: byId('edit-content'),
    focus: field => focusBelowAlert(field, byId('detail-alert')),
    request: timing => draft.send(() => api(path, {method: 'PUT', body: JSON.stringify(payload), timing})),
    message: `${key}を保存しました。`, warning: maskedNotice,
    available: ({state}) => EDITABLE_STATES.has(state), refreshAttachments: refreshEditAttachments
  });
}

function shownInOpenDetail(sent, notice, show) {
  void loadEntriesAfterChange({showLoading: false});
  if (isCurrentMutationDetail(sent)) return show();
  notifySuccess({key: sent.filename, ...notice});
  return undefined;
}

export async function saveAnswer() {
  if (!wiState.currentEntry || wiState.detailRefreshRequired || wiState.waitingMovePending || pendingDetailButton()) return;
  const button = byId('save-answer-button');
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
  const prepared = answerDraft.prepareSave(payload);
  const target = {operation: 'answer', action: `${key}へ${word}でき`, button};
  let draft;
  if (thread) {
    const read = await readAttachments(sent, {
      ...target, attachments: answerAttachments, options: {clear: clearing},
      capture: () => ({draft: prepared(), latest: wiState.currentEntry, lost: wiState.editingPostId !== editing})
    });
    if (!read || read.lost) return;
    const {files, latest} = read;
    ({draft} = read);
    Object.assign(payload, {edit_latest: editing !== ''}, files);
    base = sent.entry = editing && (!latest.answer_editable || latest.posts.at(-1)?.id !== editing) ? wiState.editingEntry : latest;
  } else draft = prepared();
  if (isCurrentMutationDetail(sent)) clearDialogMessages('detail');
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
    return shownInOpenDetail(sent, {message, warning: notice}, () => displaySentAnswer(entry, message, notice));
  };
  await submitDetailMutation({
    ...target, sent, typed: byId('answer-input'),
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
  const showConfirmed = wiState.displayMode !== 'waiting' ? null : message => shownInOpenDetail(sent, {message}, async () => {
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

export async function rateEntry(rating) {
  const entry = wiState.currentEntry;
  if (!entry || wiState.detailRefreshRequired || wiState.waitingMovePending || pendingDetailButton()) return;
  const key = entryKey(entry);
  const sent = sentFromDetail();
  const chosen = entry.rating === rating ? null : rating;
  clearDialogMessages('detail');
  await submitDetailMutation({
    operation: 'rate', sent, action: `${key}の評価を保存でき`,
    button: byId(`rate-${rating}-button`),
    request: timing => api('/api/entries/rate', {
      method: 'POST', body: JSON.stringify({filename: entry.filename, rating: chosen}), timing
    }),
    message: chosen ? `${key}に${chosen}を付けました。` : `${key}の${rating}を取り消しました。`,
    onSuccess: (message, result) => {
      if (!isCurrentMutationDetail(sent)) return notifySuccess({key, message});
      displayRated(result.entry);
      return announceDetail(message);
    },
    available: latest => latest.ratable === true, settled: '同じ評価に変わっています',
    moved: latest => latest.rating === chosen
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

export async function changeSettings() {
  const entry = wiState.currentEntry;
  if (!entry || wiState.detailRefreshRequired || entry.kind !== 'awi') return;
  const available = ({state}) => SETTABLE_STATES.has(state);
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
  wiState.detailNews.deleteClosed = false;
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
