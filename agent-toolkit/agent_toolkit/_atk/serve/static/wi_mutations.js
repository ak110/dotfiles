import {
  MUTABLE_STATES, PROCESSABLE_STATES, TERMINAL_STATES, byId, deleteEntrySnapshot, entryKey, pendingDetailButton, repositoryName, wiState
} from "./wi_state.js";
import {
  api, clearDialogMessages, deliverLateFailure, deliverOperationFailure, deliverOperationMessage, detailFailureMessage,
  firstInvalid, focusBelowAlert, openDialog, setFieldError,
  setTextMessage, showToast
} from "./wi_feedback.js";
import {
  DELETE_CONFLICT_MESSAGE, DETAIL_CONFLICT_RECOVERY, EDIT_CONFLICT_RECOVERY, answerAttachments, answerDraft, answerInputChanged, answerSavedIn, answerWord, announceDetail,
  closeDetailDialog, confirmableEntry, displayArrivedEntry, displaySentAnswer, editAttachments, editDraft, entryButtonForKey, refreshEditAttachments,
  invalidateDeleteConfirmation, refreshUserCommentMode, reloadOpenDetailFromExternalChange, setDetailMode
} from "./wi_detail.js";
import {syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {commentDraft, decisionDraft} from "./wi_drafts.js";
import {
  loadEntries
} from "./wi_list.js";
import {
  beginOperation, unansweredText
} from "./common.js";
import {
  entryStateText
} from "./wi_list_render.js";

function isCurrentMutationDetail(filename, sessionGeneration) {
  return byId('detail-dialog').open && wiState.currentEntry?.filename === filename &&
    wiState.detailSessionGeneration === sessionGeneration;
}

async function readCurrentMutationEntry(filename, sessionGeneration) {
  if (!isCurrentMutationDetail(filename, sessionGeneration)) return null;
  try {
    const refreshed = await api(`/api/entries/${encodeURIComponent(filename)}`);
    return !pendingDetailButton() && isCurrentMutationDetail(filename, sessionGeneration) ? refreshed.entry : null;
  } catch (_error) {
    return null;
  }
}

async function reloadUserCommentAfterConflict(key, sessionGeneration, matchesSaved) {
  const entry = await readCurrentMutationEntry(key, sessionGeneration);
  if (!entry || byId('user-comment-panel').hidden) return false;
  if (matchesSaved(entry)) {
    await finishDetailMutation(key, entry.filename, sessionGeneration, `${key}の入力は保存済みです。`);
    return true;
  }
  if (entry.user_comment_editable !== true) return false;
  refreshUserCommentMode(
    entry,
    `${key}の最新内容を再取得しました。内容を確認して再度保存してください。`
  );
  return true;
}

// 読んだ後に更新された項目は、確認や採否を保存せず、最新の内容を見せて読み直しを求める。 pyfltr: allow-comment
async function showUnreadUpdate(key, sessionGeneration, error, note = '') {
  if (error.payload?.code !== 'edit_conflict') return false;
  const entry = await readCurrentMutationEntry(key, sessionGeneration);
  if (!entry) return false;
  displayArrivedEntry(entry, {unsent: true});
  deliverOperationMessage(`${key}は読んだ後に更新されたため、まだ処理していません。最新の内容を表示しました。` +
    `読んでから、もう一度操作してください。${note && '書いたメモは残っています。'}`, true);
  byId('detail-dialog-body').focus({preventScroll: true});
  return true;
}

const CHECK_STATE = '一覧でいまの状態を確かめてから、必要ならもう一度操作してください。';

function reportUnconfirmedSave(key, error, button) {
  if (error.status !== undefined) return false;
  const retry = !button.disabled && !button.hidden
    ? `同じ入力のまま「${button.textContent.trim()}」をもう一度押してください。`
    : '';
  deliverOperationMessage(`${key}の保存結果は未確認です。${retry}リンクから保存内容を確認できます。`, true, [key]);
  return true;
}

function mutationFailureRecovery(key, error) {
  const recoveryRequired = error.payload?.code === 'edit_conflict' || wiState.detailRefreshRequired;
  if (!recoveryRequired) return '';
  wiState.detailRefreshRequired = true;
  syncDetailMutationAvailability();
  return ` ${key}は外部で更新されました。${byId('edit-panel').hidden ? DETAIL_CONFLICT_RECOVERY : EDIT_CONFLICT_RECOVERY}`;
}

// 失敗を、操作した詳細の中へ出すかを返す。同じ詳細で次の操作を始めていれば、その結果に任せる。 pyfltr: allow-comment
// 詳細を閉じるか別の項目へ移っていれば、対象の項目と書きかけの有無を添えて、ここで知らせる。 pyfltr: allow-comment
function failureStaysInDetail({key, sessionGeneration, failed, unanswered = '', draft = false}, error) {
  if (isCurrentMutationDetail(key, sessionGeneration)) return !pendingDetailButton();
  const unsynced = error.payload?.code === 'sync_incomplete';
  const recovery = draft && !unsynced ? '書きかけは残っています。項目を開き直すと続けられます。' : '';
  if (error.status === undefined && error.wiReason !== undefined) {
    deliverLateFailure((unanswered || `${key}の保存結果は未確認です。${error.wiReason}`) + recovery, [key]);
    return false;
  }
  const stop = /[。.]$/.test(error.wiReason ?? error.message) ? '' : '。';
  const prefix = unsynced || error.outcomeUnknown ? `${key}: ` : `${failed} `;
  deliverLateFailure(detailFailureMessage(error, prefix, stop + recovery), [key]);
  return false;
}

// 操作の対象と開いている詳細の同一性は、操作で変わり得る状態を除き、詳細を開いた単位とファイル名で判定する。
// 成功の表示と一覧の再取得を行い、一覧の再描画を終えるPromiseを返す（操作の所要の終点に使う）。
function finishDetailMutation(key, filename, sessionGeneration, message, timing = {}) {
  const sameDetail = byId('detail-dialog').open && wiState.currentEntry?.filename === filename &&
    sessionGeneration === wiState.detailSessionGeneration;
  if (sameDetail) closeDetailDialog();
  const reloaded = loadEntries({showLoading: false, timing}).then(() => {
    if (!sameDetail || document.activeElement !== document.body) return;
    (entryButtonForKey(key) || document.querySelector('.entry-select') ||
      (!byId('empty-clear-button').hidden && byId('empty-clear-button')) || byId('search-input')).focus();
  });
  if (sameDetail) deliverOperationMessage(message);
  else showToast(message);
  return reloaded;
}

// 詳細ダイアログからの全変更操作を実行する共通の処理。送信中は詳細の再読込を保留し、成功時は保留を破棄して
// 詳細を閉じ成功を通知する。失敗時は保留した再読込を実行してから例外を呼び出し元へ返し、
// 呼び出し元が表示する失敗の文を再読込の警告で上書きしない。
// 所要はボタン操作から結果の表示（詳細を閉じた後の一覧の再描画、失敗の表示）までを1件の操作として残す。
async function runDetailMutation(pendingKey, button, request, successMessage, onSuccess = null, matchesSaved = null) {
  if (pendingDetailButton()) return;
  const operation = beginOperation('wi', `mutation:${pendingKey}`, {trigger: 'click'});
  const key = entryKey(wiState.currentEntry);
  const filename = wiState.currentEntry.filename;
  const sessionGeneration = wiState.detailSessionGeneration;
  wiState.detailMutations.set(filename, button);
  wiState.detailReloadDeferred = false;
  syncDetailMutationAvailability();
  const settle = () => {
    wiState.detailMutations.delete(filename);
    syncDetailMutationAvailability();
  };
  // 応答を待たずに別の項目へ移っていれば、保留した再読込はその項目のものなので使わない。 pyfltr: allow-comment
  // 閉じて開き直した同じ項目は、操作の前の内容を表示していることがあるため、必ず読み直す。 pyfltr: allow-comment
  const takeDeferredReload = () => {
    if (wiState.currentEntry?.filename !== filename) return false;
    const deferred = wiState.detailReloadDeferred || sessionGeneration !== wiState.detailSessionGeneration;
    wiState.detailReloadDeferred = false;
    return deferred;
  };
  let result;
  try {
    result = await request(operation.timing);
  } catch (error) {
    settle();
    if (matchesSaved && (error.status === undefined || error.outcomeUnknown) && isCurrentMutationDetail(filename, sessionGeneration)) {
      const unconfirmed = {filename, sessionGeneration, matchesSaved, onSuccess};
      wiState.unconfirmedDetailSave = unconfirmed;
      if (takeDeferredReload()) {
        const saved = await reloadOpenDetailFromExternalChange({timing: operation.timing});
        const reloadHandledOutcome = wiState.unconfirmedDetailSave !== unconfirmed || wiState.detailRefreshRequired;
        if (saved || reloadHandledOutcome && isCurrentMutationDetail(filename, sessionGeneration)) {
          operation.end(saved ? 'ok' : 'error');
          return;
        }
      }
    }
    if (error.payload?.code === 'sync_incomplete' &&
        sessionGeneration === wiState.detailSessionGeneration && wiState.currentEntry?.filename === filename) {
      takeDeferredReload();
      if (pendingKey === 'delete') {
        closeDetailDialog();
        await loadEntries({showLoading: false, timing: operation.timing});
        deliverOperationFailure(error);
      } else {
        wiState.syncIncompleteNotice = {sessionGeneration, filename, message: detailFailureMessage(error)};
        // 応答はローカル保存済みを保証する。保存した値を表示へ切り替え、後続の編集では通常の入力保持へ戻す。
        setDetailMode('view');
        await reloadOpenDetailFromExternalChange({timing: operation.timing});
        await loadEntries({showLoading: false, timing: operation.timing});
        deliverOperationFailure(error);
      }
      operation.end('sync-incomplete');
      return;
    }
    if (takeDeferredReload()) {
      await (reloadOpenDetailFromExternalChange({timing: operation.timing}));
    }
    // 失敗の文は呼出し元が例外を受けて同期的に表示するため、その描画後の時刻で記録される。
    operation.end('error');
    throw error;
  }
  settle();
  const reloadDeferred = takeDeferredReload();
  const message = typeof successMessage === 'function' ? successMessage(result) : successMessage;
  if (onSuccess) {
    await onSuccess(message, result);
    operation.end('ok');
    // 応答を待つ間に届いた更新は、エージェントの返事かもしれないので確かめる。 pyfltr: allow-comment
    if (reloadDeferred) void reloadOpenDetailFromExternalChange();
    return;
  }
  void finishDetailMutation(key, filename, sessionGeneration, message, operation.timing)
    .finally(() => operation.end('ok'));
  if (reloadDeferred) void reloadOpenDetailFromExternalChange();
}

export async function saveEntry() {
  if (!wiState.currentEntry || wiState.detailRefreshRequired) return;
  const sessionGeneration = wiState.detailSessionGeneration;
  const content = byId('edit-content').value;
  setFieldError(byId('edit-content'), byId('edit-content-error'), content.trim() ? '' : 'ファイル全体を入力してください。');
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
  if (!isCurrentMutationDetail(key, sessionGeneration) || byId('edit-panel').hidden) return;
  const changesAttachments = editAttachments.changed();
  const draft = editDraft.sent();
  const matchesSaved = draft.confirm(entry => !byId('edit-panel').hidden && byId('edit-content').value === content &&
    (entry.content === content || entry.content === content + '\n') && editAttachments.savedIn(entry));
  clearDialogMessages('detail');
  try {
    await (runDetailMutation('save', byId('save-entry-button'),
      timing => draft.send(() => api(path, {method: 'PUT', body: JSON.stringify(payload), timing})),
    `${key}を保存しました。`, null, matchesSaved));
  } catch (error) {
    // 応答だけを失った保存をやり直すと、保存済みの添付と名前が重なって拒否される。 pyfltr: allow-comment
    if (error.payload?.code === 'edit_conflict' || changesAttachments && error.status === 400) {
      const entry = await readCurrentMutationEntry(key, sessionGeneration);
      if (entry && matchesSaved(entry)) {
        await finishDetailMutation(key, entry.filename, sessionGeneration, `${key}の入力は保存済みです。`);
        return;
      }
      if (entry && entry.content === payload.expected_content && refreshEditAttachments(entry)) {
        deliverOperationMessage(
          `${key}を保存できませんでした。外部で添付が更新されたため、添付の一覧を最新にしました。入力は残っています。` +
          '添付を確認し、もう一度「保存」を押してください。', true, [], {inputMode: 'edit'}
        );
        focusBelowAlert(byId('edit-content'), byId('detail-alert'));
        return;
      }
    }
    const failed = `${key}を保存できませんでした。`;
    if (!failureStaysInDetail({key, sessionGeneration, failed, draft: true}, error)) return;
    if (!reportUnconfirmedSave(key, error, byId('save-entry-button'))) {
      const recovery = mutationFailureRecovery(key, error);
      deliverOperationFailure(error, {
        prefix: `${failed} `, recovery, inputMode: wiState.detailRefreshRequired ? '' : 'edit'
      });
    }
    if (byId('detail-dialog').open && entryKey(wiState.currentEntry) === key) focusBelowAlert(byId('edit-content'), byId('detail-alert'));
  }
}

// 送信か確認の後に、開いたままの詳細へ結果を表示する。送信中に閉じた時は通知だけを出す。 pyfltr: allow-comment
function shownInOpenDetail(filename, sessionGeneration, message, show) {
  void loadEntries({showLoading: false});
  if (isCurrentMutationDetail(filename, sessionGeneration)) return show();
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
  if (thread && !clearing) answerAttachments.restoreReferences();
  const answer = byId('answer-input').value;
  setFieldError(byId('answer-input'), byId('answer-input-error'), answer.trim() || clearable ? '' : `${word}を入力してください。`);
  if (firstInvalid([byId('answer-input')])) return;
  const key = entryKey(base);
  const sessionGeneration = wiState.detailSessionGeneration;
  const payload = {filename: base.filename, answer};
  if (thread) {
    answerAttachments.showError('');
    try {
      Object.assign(payload, {edit_latest: editing !== ''}, await answerAttachments.payload({clear: clearing}));
    } catch (error) {
      answerAttachments.showError(error.message);
      return;
    }
    // ファイルを読む間に、同じ保存が始まったか、詳細が替わったか、編集していた投稿を直せなくなった。 pyfltr: allow-comment
    if (!isCurrentMutationDetail(key, sessionGeneration) || wiState.waitingMovePending || pendingDetailButton() ||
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
      // エージェントの着手のように投稿が増えない更新なら、最新の内容へ送り直す。 pyfltr: allow-comment
      const latest = (await api(`/api/entries/${encodeURIComponent(key)}`, {timing}).catch(() => { throw error; })).entry;
      const posts = entry => JSON.stringify((entry.posts ?? []).map(post => post.id));
      if (latest.thread !== true || posts(latest) !== posts(base)) throw error;
      return await request(latest);
    }
  });
  const showSent = (message, result) => shownInOpenDetail(key, sessionGeneration, message,
    () => displaySentAnswer(result?.entry ?? wiState.currentEntry, message));
  try {
    await (runDetailMutation('answer', byId('save-answer-button'), send, result =>
      result.state === 'adopted' ? `${key}の${word}を保存し、採用済みへ移しました。` :
        answer.trim() ? `${key}へ${word}しました。` : `${key}の${word}を削除しました。`,
    showSent, matchesSaved));
  } catch (error) {
    if (error.payload?.code === 'edit_conflict') {
      const entry = await readCurrentMutationEntry(key, sessionGeneration);
      if (entry && matchesSaved(entry)) {
        showSent(`${key}の入力は保存済みです。`, {entry});
        return;
      }
      if (entry && thread) {
        displayArrivedEntry(entry, {unsent: true});
        byId('answer-input').focus({preventScroll: true});
        return;
      }
    }
    // 外部で添付だけが増えて名前が重なった保存は、添付の名前を付け替えてから保存し直せるようにする。 pyfltr: allow-comment
    let recovery = '';
    if (error.status === 400 && payload.attachments) {
      const entry = await readCurrentMutationEntry(key, sessionGeneration);
      if (entry?.content === base.content && answerAttachments.refresh(entry)) {
        recovery = ' 添付の名前を付け替えました。もう一度送ってください。';
      }
    }
    const failed = `${key}へ${word}できませんでした。`;
    if (!failureStaysInDetail({key, sessionGeneration, failed, draft: true}, error)) return;
    if (!reportUnconfirmedSave(key, error, byId('save-answer-button'))) {
      deliverOperationFailure(error, {prefix: `${failed} `, recovery: recovery || mutationFailureRecovery(key, error)});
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
  // 未保存の返信を確認で閉じて失わないよう、送信か入力の消去を先に求める。 pyfltr: allow-comment
  if (entry.thread === true && !byId('answer-panel').hidden && answerInputChanged()) {
    setFieldError(byId('answer-input'), byId('answer-input-error'),
      `書いた返信がまだ残っています。先に「${byId('save-answer-button').textContent}」を押すか、入力を消してから確認してください。`);
    byId('answer-input').focus();
    return;
  }
  const key = entryKey(entry);
  const sessionGeneration = wiState.detailSessionGeneration;
  const replied = entry.unconfirmed_reply === true;
  const payload = replied
    ? {filename: entry.filename, expected_content: entry.content}
    : {filenames: [entry.filename], expected_content: entry.content, ...(entry.state === 'hold' ? {state: 'hold'} : {})};
  clearDialogMessages('detail');
  // 判断待ちでは続けて次の項目へ移れるよう、閉じずに状態の変化を見せる。 pyfltr: allow-comment
  const showConfirmed = wiState.displayMode !== 'waiting' ? null : message => shownInOpenDetail(key, sessionGeneration, message, async () => {
    await reloadOpenDetailFromExternalChange();
    if (!isCurrentMutationDetail(key, sessionGeneration)) return;
    announceDetail(message);
    const next = byId('waiting-next-button');
    (next.disabled ? byId('detail-dialog-body') : next).focus();
  });
  try {
    await (runDetailMutation('confirm-report', byId('confirm-report-button'),
      timing => api(`/api/entries/${replied ? 'confirm-reply' : 'adopt'}`, {method: 'POST', body: JSON.stringify(payload), timing}),
      `${key}を確認済みにしました。`, showConfirmed));
  } catch (error) {
    if (await showUnreadUpdate(key, sessionGeneration, error)) return;
    const failed = `${key}を確認済みにできませんでした。`;
    const unanswered = unansweredText(`${key}を確認済みにできた`, CHECK_STATE);
    if (!failureStaysInDetail({key, sessionGeneration, failed, unanswered}, error)) return;
    deliverOperationFailure(error, {prefix: `${failed} `, recovery: mutationFailureRecovery(key, error), unanswered});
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
  // 空の保存はユーザーコメント節の削除を表す。節が無い項目では本文を変えずに終える。
  const savedMessage = comment.trim() ? `${key}のユーザーコメントを保存しました。` :
    wiState.currentEntry.user_comment == null ? `${key}にはユーザーコメントが無いため、変更していません。` :
      `${key}のユーザーコメントを削除しました。`;
  const sessionGeneration = wiState.detailSessionGeneration;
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
        await (reloadUserCommentAfterConflict(key, sessionGeneration, matchesSaved))) return;
    const failed = `${key}のユーザーコメントを保存できませんでした。`;
    if (!failureStaysInDetail({key, sessionGeneration, failed, draft: true}, error)) return;
    if (!reportUnconfirmedSave(key, error, byId('save-user-comment-button'))) {
      deliverOperationFailure(error, {
        prefix: `${failed} `,
        inputMode: wiState.detailRefreshRequired ? '' : 'user-comment'
      });
    }
    if (byId('detail-dialog').open && entryKey(wiState.currentEntry) === key) input.focus();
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
  const completedAction = {
    adopt: '採用しました', reject: '却下しました', hold: '保留しました', unhold: '保留解除しました',
    'return-to-inbox': 'inboxへ戻しました'
  }[action];
  const sessionGeneration = wiState.detailSessionGeneration;
  const draft = decisionDraft.sent();
  try {
    await (runDetailMutation(`transition-${action}`,
      byId(action === 'adopt' || action === 'reject' ? `confirm-${action}-button` : `${action}-button`),
      timing => draft.send(() => api(`/api/entries/${action}`, {method: 'POST', body: JSON.stringify(payload), timing})),
      `${key}を${completedAction}。`));
  } catch (error) {
    if (await showUnreadUpdate(key, sessionGeneration, error, payload.note)) return;
    const failed = `${key}を処理できませんでした。`;
    const unanswered = unansweredText(`${key}を処理できた`, CHECK_STATE);
    if (!failureStaysInDetail({key, sessionGeneration, failed, unanswered, draft: Boolean(payload.note)}, error)) return;
    deliverOperationFailure(error, {
      prefix: `${failed} `,
      unanswered,
      inputMode: !wiState.detailRefreshRequired && (action === 'adopt' || action === 'reject') ? `decide-${action}` : ''
    });
  }
}

export async function changePriority() {
  const entry = wiState.currentEntry;
  if (!entry || wiState.detailRefreshRequired || entry.kind !== 'awi' || !['inbox', 'hold'].includes(entry.state)) return;
  const sessionGeneration = wiState.detailSessionGeneration;
  const key = entryKey(entry);
  const button = byId('priority-button');
  const priority = byId('priority-select').value;
  const payload = {state: entry.state, priority, expected_content: entry.content};
  const path = `/api/entries/${encodeURIComponent(entry.filename)}/priority`;
  try {
    await runDetailMutation('priority', button, timing => api(path, {method: 'POST', body: JSON.stringify(payload), timing}),
    `priorityを${priority}にしました。`);
  } catch (error) {
    const failed = `${key}のpriorityを変更できませんでした。`;
    const unanswered = unansweredText(`${key}のpriorityを変更できた`, CHECK_STATE);
    if (!failureStaysInDetail({key, sessionGeneration, failed, unanswered}, error)) return;
    if (!reportUnconfirmedSave(key, error, button)) {
      deliverOperationFailure(error, {
        prefix: 'priorityを変更できませんでした。 ',
        recovery: mutationFailureRecovery(key, error)
      });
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
  const sessionGeneration = wiState.detailSessionGeneration;
  clearDialogMessages('delete');
  try {
    await (runDetailMutation('delete', byId('delete-submit-button'),
      timing => api('/api/entries/remove', {method: 'POST', body: JSON.stringify(payload), timing}), `${key}を削除しました。`));
  } catch (error) {
    const failed = `${key}を削除できませんでした。`;
    const unanswered = unansweredText(`${key}を削除できた`, '一覧に残っているか確かめてください。');
    if (!failureStaysInDetail({key, sessionGeneration, failed, unanswered}, error)) return;
    const prefix = `${failed} `;
    if (error.payload?.code === 'edit_conflict') {
      invalidateDeleteConfirmation();
      wiState.detailRefreshRequired = true;
      syncDetailMutationAvailability();
      setTextMessage('detail-alert', detailFailureMessage(error, prefix, ` ${DELETE_CONFLICT_MESSAGE}`));
      byId('detail-dialog-body').focus();
    } else {
      deliverOperationFailure(error, {prefix, unanswered});
      if (byId('delete-dialog').open) byId('delete-close-button').focus();
    }
  }
}
