import {
  MUTABLE_STATES, PROCESSABLE_STATES, TERMINAL_STATES, byId, deleteEntrySnapshot, entryKey, repositoryName, wiState
} from "./wi_state.js";
import {
  api, clearDialogMessages, deliverOperationFailure, deliverOperationMessage, detailFailureMessage,
  firstInvalid, focusBelowAlert, openDialog, runPending, setFieldError,
  setTextMessage, showToast
} from "./wi_feedback.js";
import {
  DELETE_CONFLICT_MESSAGE, DETAIL_CONFLICT_RECOVERY, EDIT_CONFLICT_RECOVERY, answerAttachments, answerInputChanged, answerSavedIn, answerWord,
  closeDetailDialog, confirmableEntry, editAttachments, entryButtonForKey, refreshEditAttachments,
  invalidateDeleteConfirmation, refreshUserCommentMode, reloadOpenDetailFromExternalChange, setDetailMode,
  syncDetailMutationAvailability, waitingAnswerSavable
} from "./wi_detail.js";
import {
  loadEntries
} from "./wi_list.js";
import {
  beginOperation
} from "./common.js";
import {
  advanceWaiting
} from "./wi_waiting.js";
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
    return !wiState.detailMutationPending && isCurrentMutationDetail(filename, sessionGeneration) ? refreshed.entry : null;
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

// 操作の対象と開いている詳細の同一性は、操作で変わり得る状態を除き、詳細を開いた単位とファイル名で判定する。
// 成功の表示と一覧の再取得を行い、一覧の再描画を終えるPromiseを返す（操作の所要の終点に使う）。
function finishDetailMutation(key, filename, sessionGeneration, message, timing = {}) {
  const sameDetail = byId('detail-dialog').open && wiState.currentEntry?.filename === filename &&
    sessionGeneration === wiState.detailSessionGeneration;
  if (sameDetail) closeDetailDialog({force: true});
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
async function runDetailMutation(pendingKey, pendingOptions, request, successMessage, onSuccess = null, matchesSaved = null) {
  if (wiState.pendingOperations.has(pendingKey)) return;
  const operation = beginOperation('wi', `mutation:${pendingKey}`, {trigger: 'click'});
  const key = entryKey(wiState.currentEntry);
  const filename = wiState.currentEntry.filename;
  const sessionGeneration = wiState.detailSessionGeneration;
  wiState.detailMutationPending = true;
  wiState.detailReloadDeferred = false;
  let result;
  try {
    result = await (runPending(pendingKey, pendingOptions, () => request(operation.timing)));
  } catch (error) {
    wiState.detailMutationPending = false;
    if (matchesSaved && (error.status === undefined || error.outcomeUnknown) && isCurrentMutationDetail(filename, sessionGeneration)) {
      const unconfirmed = {filename, sessionGeneration, matchesSaved, onSuccess};
      wiState.unconfirmedDetailSave = unconfirmed;
      if (wiState.detailReloadDeferred) {
        wiState.detailReloadDeferred = false;
        const saved = await reloadOpenDetailFromExternalChange({timing: operation.timing});
        const reloadHandledOutcome = wiState.unconfirmedDetailSave !== unconfirmed || wiState.detailRefreshRequired;
        if (saved || reloadHandledOutcome) {
          operation.end(saved ? 'ok' : 'error');
          return;
        }
      }
    }
    if (pendingKey === 'answer' && wiState.waitingAdvancePending) {
      wiState.detailReloadDeferred = false;
      if (error.payload?.code === 'sync_incomplete') {
        wiState.waitingSavedFilename = filename;
        wiState.detailRefreshRequired = true;
      }
      operation.end('error');
      throw error;
    }
    if (error.payload?.code === 'sync_incomplete' &&
        sessionGeneration === wiState.detailSessionGeneration && wiState.currentEntry?.filename === filename) {
      wiState.detailReloadDeferred = false;
      if (pendingKey === 'delete') {
        closeDetailDialog({force: true});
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
    if (wiState.detailReloadDeferred) {
      wiState.detailReloadDeferred = false;
      await (reloadOpenDetailFromExternalChange({timing: operation.timing}));
    }
    // 失敗の文は呼出し元が例外を受けて同期的に表示するため、その描画後の時刻で記録される。
    operation.end('error');
    throw error;
  } finally {
    wiState.detailMutationPending = false;
  }
  wiState.detailReloadDeferred = false;
  const message = typeof successMessage === 'function' ? successMessage(result) : successMessage;
  if (onSuccess) {
    await onSuccess(message);
    operation.end('ok');
    return;
  }
  void finishDetailMutation(key, filename, sessionGeneration, message, operation.timing)
    .finally(() => operation.end('ok'));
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
  const matchesSaved = entry => !byId('edit-panel').hidden && byId('edit-content').value === content &&
    (entry.content === content || entry.content === content + '\n') && editAttachments.savedIn(entry);
  clearDialogMessages('detail');
  try {
    await (runDetailMutation('save', {
      container: byId('detail-shell'), button: byId('save-entry-button')
    }, timing => api(path, {method: 'PUT', body: JSON.stringify(payload), timing}),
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
    if (!isCurrentMutationDetail(key, sessionGeneration) || wiState.detailMutationPending) return;
    if (!reportUnconfirmedSave(key, error, byId('save-entry-button'))) {
      const recovery = mutationFailureRecovery(key, error);
      deliverOperationFailure(error, {
        prefix: `${key}を保存できませんでした。 `, recovery, inputMode: wiState.detailRefreshRequired ? '' : 'edit'
      });
    }
    if (byId('detail-dialog').open && entryKey(wiState.currentEntry) === key) focusBelowAlert(byId('edit-content'), byId('detail-alert'));
  }
}

function waitingAdvancer(savedEntry, sessionGeneration) {
  return async message => {
    wiState.waitingSavedFilename = savedEntry.filename;
    wiState.detailMutationPending = true;
    wiState.waitingAdvancePending = true;
    syncDetailMutationAvailability();
    try {
      await advanceWaiting(savedEntry, sessionGeneration, message);
    } finally {
      wiState.waitingAdvancePending = false;
      wiState.detailMutationPending = false;
      wiState.detailReloadDeferred = false;
      syncDetailMutationAvailability();
    }
  };
}

export async function saveAnswer({next = false} = {}) {
  if (!wiState.currentEntry || wiState.detailRefreshRequired || wiState.waitingAdvancePending || wiState.detailMutationPending) return;
  const advance = next && wiState.displayMode === 'waiting';
  if (advance && !waitingAnswerSavable()) return;
  const base = wiState.currentEntry;
  const thread = base.thread === true;
  const word = answerWord(base);
  const clearable = thread ? wiState.editingPostId !== '' && !answerAttachments.hasPending() : base.answered;
  const clearing = clearable && !byId('answer-input').value.trim();
  if (thread && !clearing) answerAttachments.restoreReferences();
  const answer = byId('answer-input').value;
  setFieldError(byId('answer-input'), byId('answer-input-error'), answer.trim() || clearable ? '' : `${word}を入力してください。`);
  if (firstInvalid([byId('answer-input')])) return;
  const key = entryKey(wiState.currentEntry);
  const sessionGeneration = wiState.detailSessionGeneration;
  const payload = {
    filename: base.filename,
    state: base.state,
    answer,
    expected_content: base.content
  };
  if (thread) {
    answerAttachments.showError('');
    try {
      Object.assign(payload, {edit_latest: wiState.editingPostId !== ''}, await answerAttachments.payload({clear: clearing}));
    } catch (error) {
      answerAttachments.showError(error.message);
      return;
    }
    // ファイルを読む間に、同じ保存が始まったか詳細が替わった。 pyfltr: allow-comment
    if (!isCurrentMutationDetail(key, sessionGeneration) || wiState.waitingAdvancePending || wiState.detailMutationPending) return;
  }
  const matchesSaved = entry => (entry.thread === true || entry.answered === Boolean(answer.trim())) &&
    !byId('answer-panel').hidden && byId('answer-input').value === answer && answerSavedIn(entry, base);
  clearDialogMessages('detail');
  const showNext = advance ? waitingAdvancer({...wiState.currentEntry}, sessionGeneration) : null;
  if (advance) wiState.waitingAdvancePending = true;
  try {
    await (runDetailMutation('answer', {
      container: byId('detail-shell'), button: byId(advance ? 'save-next-answer-button' : 'save-answer-button')
    }, timing => api('/api/entries/answer', {method: 'POST', body: JSON.stringify(payload), timing}), result =>
      result.state === 'adopted' ? `${key}の${word}を保存し、採用済みへ移しました。` :
        answer.trim() ? `${key}へ${word}しました。` : `${key}の${word}を削除しました。`,
    showNext, matchesSaved));
  } catch (error) {
    if (error.payload?.code === 'edit_conflict') {
      const entry = await readCurrentMutationEntry(key, sessionGeneration);
      if (entry && matchesSaved(entry)) {
        const saved = `${key}の入力は保存済みです。`;
        if (showNext) await showNext(saved);
        else await finishDetailMutation(key, entry.filename, sessionGeneration, saved);
        return;
      }
    }
    // 外部で添付だけが増えて名前が重なった保存は、添付の名前を付け替えてから保存し直せるようにする。 pyfltr: allow-comment
    let recovery = '';
    if (error.status === 400 && payload.attachments) {
      const entry = await readCurrentMutationEntry(key, sessionGeneration);
      if (entry?.content === payload.expected_content && answerAttachments.refresh(entry)) {
        recovery = ' 添付の名前を付け替えました。もう一度保存してください。';
      }
    }
    if (!isCurrentMutationDetail(key, sessionGeneration) || wiState.detailMutationPending) return;
    if (advance) {
      wiState.waitingAdvancePending = false;
      syncDetailMutationAvailability();
    }
    const button = byId(advance ? 'save-next-answer-button' : 'save-answer-button');
    if (!reportUnconfirmedSave(key, error, button)) {
      deliverOperationFailure(error, {prefix: `${key}へ${word}できませんでした。 `, recovery: recovery || mutationFailureRecovery(key, error)});
    }
    if (byId('detail-dialog').open && entryKey(wiState.currentEntry) === key) byId('answer-input').focus();
  } finally {
    if (advance) wiState.waitingAdvancePending = false;
    syncDetailMutationAvailability();
  }
}

export async function confirmReport({next = false} = {}) {
  const entry = wiState.currentEntry;
  if (!confirmableEntry(entry) || wiState.detailRefreshRequired ||
      wiState.waitingAdvancePending || wiState.detailMutationPending) return;
  const advance = next && wiState.displayMode === 'waiting';
  // 未保存の返信を確認で閉じて失わないよう、保存か入力の消去を先に求める。 pyfltr: allow-comment
  if (entry.thread === true && !byId('answer-panel').hidden && answerInputChanged()) {
    const save = advance ? '保存して次へ' : '返信を保存';
    setFieldError(byId('answer-input'), byId('answer-input-error'),
      `返信が保存されていません。先に「${save}」で保存するか、入力を消してから確認してください。`);
    byId('answer-input').focus();
    return;
  }
  const key = entryKey(entry);
  const sessionGeneration = wiState.detailSessionGeneration;
  const replied = entry.unconfirmed_reply === true;
  const payload = replied
    ? {filename: entry.filename, expected_content: entry.content}
    : {filenames: [entry.filename], ...(entry.state === 'hold' ? {state: 'hold'} : {})};
  const button = byId(advance ? 'confirm-report-next-button' : 'confirm-report-button');
  clearDialogMessages('detail');
  if (advance) wiState.waitingAdvancePending = true;
  try {
    await (runDetailMutation('confirm-report', {container: byId('detail-shell'), button},
      timing => api(`/api/entries/${replied ? 'confirm-reply' : 'adopt'}`, {method: 'POST', body: JSON.stringify(payload), timing}),
      `${key}を確認済みにしました。`, advance ? waitingAdvancer({...entry}, sessionGeneration) : null));
  } catch (error) {
    if (!isCurrentMutationDetail(key, sessionGeneration) || wiState.detailMutationPending) return;
    deliverOperationFailure(error, {prefix: `${key}を確認済みにできませんでした。 `, recovery: mutationFailureRecovery(key, error)});
  } finally {
    if (advance) wiState.waitingAdvancePending = false;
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
  const matchesSaved = entry => !byId('user-comment-panel').hidden &&
    input.value === comment && (entry.user_comment ?? '') === comment.trim();
  clearDialogMessages('detail');
  try {
    await (runDetailMutation('user-comment', {
      container: byId('detail-shell'), button: byId('save-user-comment-button')
    }, timing => api('/api/entries/user-comment', {method: 'POST', body: JSON.stringify(payload), timing}),
    savedMessage, null, matchesSaved));
  } catch (error) {
    if (error.payload?.code === 'edit_conflict' &&
        await (reloadUserCommentAfterConflict(key, sessionGeneration, matchesSaved))) return;
    if (!isCurrentMutationDetail(key, sessionGeneration) || wiState.detailMutationPending) return;
    if (!reportUnconfirmedSave(key, error, byId('save-user-comment-button'))) {
      deliverOperationFailure(error, {
        prefix: `${key}のユーザーコメントを保存できませんでした。 `,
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
  if (note && (action === 'adopt' || action === 'reject')) payload.note = note;
  const completedAction = {
    adopt: '採用しました', reject: '却下しました', hold: '保留しました', unhold: '保留解除しました',
    'return-to-inbox': 'inboxへ戻しました'
  }[action];
  try {
    await (runDetailMutation(`transition-${action}`, {
      container: byId('detail-shell'),
      button: byId(action === 'adopt' || action === 'reject' ? `confirm-${action}-button` : `${action}-button`)
    }, timing => api(`/api/entries/${action}`, {method: 'POST', body: JSON.stringify(payload), timing}), `${key}を${completedAction}。`));
  } catch (error) {
    deliverOperationFailure(error, {
      prefix: `${key}を処理できませんでした。 `,
      inputMode: !wiState.detailRefreshRequired && (action === 'adopt' || action === 'reject') ? `decide-${action}` : ''
    });
  }
}

export async function toggleWhenIdle() {
  const entry = wiState.currentEntry;
  if (!entry || wiState.detailRefreshRequired || entry.kind !== 'awi' || !['inbox', 'hold'].includes(entry.state)) return;
  const sessionGeneration = wiState.detailSessionGeneration;
  const key = entryKey(entry);
  const button = byId('when-idle-button');
  const enabled = entry.when_idle !== true;
  const payload = {state: entry.state, enabled, expected_content: entry.content};
  const path = `/api/entries/${encodeURIComponent(entry.filename)}/when-idle`;
  try {
    await runDetailMutation('when-idle', {
      container: byId('detail-shell'), button
    }, timing => api(path, {method: 'POST', body: JSON.stringify(payload), timing}),
    enabled ? '後回しにしました。' : '通常の順番に戻しました。');
  } catch (error) {
    if (!isCurrentMutationDetail(entry.filename, sessionGeneration) || wiState.detailMutationPending) return;
    if (!reportUnconfirmedSave(key, error, button)) {
      deliverOperationFailure(error, {
        prefix: '後回しの設定を更新できませんでした。 ',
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
  clearDialogMessages('delete');
  try {
    await (runDetailMutation('delete', {
      container: byId('delete-form'), button: byId('delete-submit-button')
    }, timing => api('/api/entries/remove', {method: 'POST', body: JSON.stringify(payload), timing}), `${key}を削除しました。`));
  } catch (error) {
    const prefix = `${key}を削除できませんでした。 `;
    if (error.payload?.code === 'edit_conflict' && byId('detail-dialog').open) {
      invalidateDeleteConfirmation();
      wiState.detailRefreshRequired = true;
      syncDetailMutationAvailability();
      setTextMessage('detail-alert', detailFailureMessage(error, prefix, ` ${DELETE_CONFLICT_MESSAGE}`));
      byId('detail-dialog-body').focus();
    } else {
      deliverOperationFailure(error, {prefix});
      if (byId('delete-dialog').open) byId('delete-close-button').focus();
    }
  }
}
