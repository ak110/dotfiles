import {initializePush, recheckPush} from "./wi_push.js";
import {
  beginUserListOperation, cancelSearchTimer, clearFilters, enableNotifications, endUserListOperation,
  isCurrentUserListOperation, loadBranchRegistry, loadEntries, loadTargetRepos, movePage, prepareOtherLists, refreshKnownEntries,
  showKeptList, syncNotificationButton
} from "./wi_list.js";
import {
  beginOperation, bindSearchScopeTooltip, connectEvents, notifyDelayMs, readFailure, resyncWhenVisible, attachScrollEdges, setUpdateError
} from "./common.js";
import {bindCopyButton} from "./copy_button.js";
import {
  api, detailFailureMessage, resolveFailure, runPending, scrollAreaOf, setGlobalError, showCopyFailure
} from "./wi_feedback.js";
import {
  byId, wiState
} from "./wi_state.js";
import {
  refreshCooldownDisplays, restoreListFromUrl, setDisplayMode, writeListUrl
} from "./wi_list_render.js";
import {
  closeDeleteDialog, closeDetailDialog, closeIdleDetailForNotification, detailRead, reloadOpenDetailFromExternalChange,
  restoreEntryFromUrl
} from "./wi_detail.js";
import {
  enterDecision, enterEdit, enterUserComment, reloadEditFromLatest
} from "./wi_detail_inputs.js";
import {chooseSetting, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {
  changeCreateKind, closeCreateDialog, createEntry, openCreateDialog, storeCreateDraft, updateCreateBranchChoices,
  updateCreateChoices, updateCreateFields
} from "./wi_create.js";
import {
  changeSettings, confirmReport, deleteEntry, openDeleteDialog, rateEntry, saveAnswer, saveEntry, saveUserComment, transitionDetail
} from "./wi_mutations.js";
import {
  moveWaiting
} from "./wi_waiting.js";
import {
  registerScreen
} from "./shell.js";

async function synchronizeAndLoad() {
  const payload = {};
  cancelSearchTimer();
  const operation = beginUserListOperation();
  const measured = beginOperation('wi', 'sync', {trigger: 'click'});
  const timing = measured.timing;
  let syncFailed = false;
  try {
    await (runPending('sync', {
      container: byId('wi-page-toolbar'), button: byId('refresh-button')
    }, async () => {
      let syncFailure = null;
      try {
        await api('/api/sync', {method: 'POST', body: JSON.stringify(payload), timing, timeoutMs: 300_000});
        resolveFailure('sync');
      } catch (error) {
        syncFailure = error;
        syncFailed = true;
      }
      const listed = isCurrentUserListOperation(operation) ? loadEntries({announce: true, timing}) : null;
      void loadTargetRepos({timing});
      void loadBranchRegistry({timing});
      if (syncFailure) {
        // この失敗の文は、`git_failure_next_action`が端末と保存先を操作の中に入れる。 pyfltr: allow-comment(連動先)
        const located = syncFailure.payload?.code === 'git_sync_failed';
        setGlobalError(located ? syncFailure.wiReason :
          detailFailureMessage(syncFailure, syncFailure.outcomeUnknown ? '' : 'Git同期に失敗しました。'), 'sync', {located, pressed: true});
      }
      await listed;
    }));
  } finally {
    endUserListOperation(operation);
    measured.end(syncFailed ? 'error' : 'ok');
  }
}

async function handleFilterChange({reloadRepos = false, mode = 'search'} = {}) {
  setDisplayMode(mode);
  wiState.currentPage = 1;
  wiState.pagination.page = 1;
  writeListUrl();
  await showConditions({reloadRepos});
}

async function restoreFromUrl() {
  await Promise.all([restoreListFromUrl() && showConditions({reloadRepos: true}), restoreEntryFromUrl()]);
}

async function showConditions({reloadRepos}) {
  cancelSearchTimer();
  const operation = beginUserListOperation();
  if (showKeptList()) {
    const loaded = loadEntries({showLoading: false});
    endUserListOperation(operation);
    await loaded;
    return;
  }
  try {
    if (reloadRepos) {
      await Promise.all([loadEntries({announce: true}), loadTargetRepos()]);
      return;
    }
    await (loadEntries({announce: true}));
  } finally {
    endUserListOperation(operation);
  }
}

let externalReloadRunning = null;
let externalReloadQueued = null;

// 変更通知・再接続・表示復帰による再読込を1件ずつ実行し、実行中に届いた要求は1回にまとめて後で実行する。
// 通知が続く間に同じ再取得を重ねて参照の実行枠を占め、ユーザーの操作を待たせないためである。
// pyfltr: allow-comment(判断の理由)
export function reloadFromExternalChange(trigger = 'resync', event = null) {
  const request = {trigger, notify_delay_ms: event ? notifyDelayMs(event) : undefined, receivedAt: performance.now()};
  if (externalReloadRunning) {
    if (externalReloadQueued) externalReloadQueued.trigger = request.trigger;
    else externalReloadQueued = request;
    return externalReloadRunning;
  }
  externalReloadRunning = (async () => {
    let next = request;
    while (next) {
      externalReloadQueued = null;
      const operation = beginOperation('wi', 'external-reload', {
        startedAt: next.receivedAt, trigger: next.trigger,
        ...(Number.isFinite(next.notify_delay_ms) ? {notify_delay_ms: next.notify_delay_ms} : {})
      });
      let outcome = 'ok';
      try {
        await reloadFromExternalChangeOnce(operation.timing);
      } catch (error) {
        outcome = 'error';
        throw error;
      } finally {
        operation.end(outcome);
      }
      next = externalReloadQueued;
    }
  })().finally(() => {
    externalReloadRunning = null;
  });
  return externalReloadRunning;
}

async function reloadFromExternalChangeOnce(timing = {}) {
  void refreshKnownEntries({notify: true, timing}).catch(() => {});
  if (wiState.userListOperation) {
    wiState.externalListReloadPending = true;
    return;
  }
  void loadTargetRepos({timing});
  await (loadEntries({announce: false, showLoading: false, timing}));
  void prepareOtherLists();
  await reloadOpenDetailFromExternalChange({timing});
}

function attachDialogCloseHandlers(dialogId, closeButtonId, close) {
  const dialog = byId(dialogId);
  byId(closeButtonId).addEventListener('click', close);
  dialog.querySelector('[id$="-cancel-button"]')?.addEventListener('click', close);
  dialog.addEventListener('cancel', event => {
    // ファイル選択の取り消しも、同じ名前で中の入力欄から伝わる。 pyfltr: allow-comment(外部制約)
    if (event.target !== dialog) return;
    event.preventDefault();
    close();
  });
}

function handleSearchInput(event) {
  cancelSearchTimer();
  const operation = beginUserListOperation();
  if (wiState.searchComposing || event?.isComposing) return;
  setDisplayMode('search', {openOptions: false});
  wiState.currentPage = 1;
  wiState.pagination.page = 1;
  writeListUrl();
  wiState.searchTimer = setTimeout(() => {
    wiState.searchTimer = null;
    void loadEntries({announce: true}).finally(() => endUserListOperation(operation));
  }, 250);
}

function handleClearFilters(event) {
  const button = event.currentTarget;
  const wasFocused = button === document.activeElement;
  void clearFilters({mode: 'search'});
  if (wasFocused && button.getClientRects().length === 0) {
    byId('search-input').focus();
  }
}

function showFilterHint(select, hint) {
  const field = select.closest('.filter-field');
  const scroller = field.closest('.wi-screen-scroll');
  field.parentElement.append(hint);
  hint.hidden = false;
  // 低い画面では、同じ段の最後の欄の直後に説明を置く。 pyfltr: allow-comment(判断の理由)
  if (hint.getBoundingClientRect().bottom - field.getBoundingClientRect().top > scroller.clientHeight) {
    const fields = [...field.parentElement.querySelectorAll('.filter-field')];
    const last = fields.findLast(item => item.offsetHeight && item.offsetTop === field.offsetTop);
    (last ?? field).after(hint);
  }
  hint.scrollIntoView({block: 'nearest', behavior: 'instant'});
}

function bindFilterHints() {
  const filters = byId('wi-filter-options');
  // 一覧を押したまま行が動くのを防ぐ。タッチの擬似マウス操作ではpointerupの後にblurが発生する。
  // pyfltr: allow-comment(判断の理由)
  let deferred;
  const release = () => {
    if (!deferred) return;
    deferred.hidden = true;
    delete deferred.dataset.deferred;
    deferred = null;
  };
  document.addEventListener('mouseup', release, true);
  window.addEventListener('blur', release);
  for (const select of filters.querySelectorAll('select[aria-describedby]')) {
    const hint = byId(select.getAttribute('aria-describedby'));
    select.addEventListener('focus', () => {
      release();
      showFilterHint(select, hint);
    });
    select.addEventListener('blur', () => {
      if (document.querySelector(':active')) {
        hint.dataset.deferred = '';
        deferred = hint;
      } else {
        hint.hidden = true;
      }
    });
    select.addEventListener('keydown', event => {
      if (event.key === 'Escape') hint.hidden = true;
    });
    // タッチでも選択肢を開かずに説明を読めるよう、ラベルと選択欄で操作を分ける。 pyfltr: allow-comment(判断の理由)
    select.labels[0].addEventListener('click', event => {
      event.preventDefault();
      if (document.activeElement === select) showFilterHint(select, hint);
      else select.focus();
    });
  }
}

function bindEvents() {
  bindFilterHints();
  byId('entry-list').addEventListener('focusout', ({target}) => target.classList.remove('clipped-reference'));
  byId('entry-list').addEventListener('focusin', ({target, relatedTarget}) => {
    const cell = target.closest('.summary-cell');
    if (cell && target.matches(':focus-visible')) {
      const box = target.getBoundingClientRect();
      const view = cell.getBoundingClientRect();
      if (box.left < view.left || box.right > view.right || box.top < view.top || box.bottom > view.bottom) {
        target.classList.add('clipped-reference');
      }
    }
    // 再描画で前の行が消えた後のフォーカス復元では、読んでいる位置を保つ。 pyfltr: allow-comment(判断の理由)
    if (!relatedTarget) return;
    if (target.matches(':focus-visible')) target.scrollIntoView({block: 'nearest', inline: 'nearest'});
  });
  document.addEventListener('atk-repository-settings-change', () => {
    void initialization.then(() => Promise.all([loadBranchRegistry(), reloadFromExternalChange()]));
  });
  globalThis.addEventListener?.('popstate', () => { void restoreFromUrl(); });
  document.addEventListener('atk-notification-target-will-open', closeIdleDetailForNotification);
  byId('previous-page-button').addEventListener('click', () => { void movePage(-1); });
  bindSearchScopeTooltip(byId('search-input'));
  const detailFilename = () => byId('detail-filename').textContent;
  bindCopyButton(byId('detail-copy'), {
    key: 'detail', label: detailFilename, read: detailFilename, status: byId('detail-announcement'),
    fail: showCopyFailure
  });
  byId('next-page-button').addEventListener('click', () => { void movePage(1); });
  byId('refresh-button').addEventListener('click', synchronizeAndLoad);
  byId('notification-button').addEventListener('click', () => { void enableNotifications(); });
  byId('create-target').addEventListener('input', () => {
    byId('create-branch').replaceChildren();
    updateCreateBranchChoices();
  });
  byId('create-button').addEventListener('click', event => openCreateDialog(event.currentTarget));
  byId('empty-create-button').addEventListener('click', event => openCreateDialog(event.currentTarget));
  byId('clear-filters-button').addEventListener('click', handleClearFilters);
  byId('empty-clear-button').addEventListener('click', () => clearFilters({mode: 'search'}));
  byId('wi-mode-normal').addEventListener('change', () => {
    byId('search-input').value = '';
    void handleFilterChange({mode: 'normal'});
  });
  byId('wi-mode-search').addEventListener('change', () => {
    void handleFilterChange();
  });
  byId('wi-mode-search').addEventListener('click', () => {
    if (wiState.displayMode === 'search' && byId('wi-filter-options').hidden) setDisplayMode('search');
  });
  byId('wi-mode-waiting').addEventListener('change', () => {
    byId('search-input').value = '';
    void handleFilterChange({mode: 'waiting'});
  });
  byId('empty-all-states-button').addEventListener('click', () => {
    byId('state-filter').value = 'all';
    handleFilterChange({reloadRepos: true});
  });
  byId('empty-all-periods-button').addEventListener('click', () => {
    byId('period-filter').value = 'all';
    handleFilterChange();
  });
  byId('kind-filter').addEventListener('change', () => { void handleFilterChange(); });
  byId('state-filter').addEventListener('change', () => { void handleFilterChange({reloadRepos: true}); });
  byId('period-filter').addEventListener('change', () => { void handleFilterChange(); });
  byId('answer-filter').addEventListener('change', () => { void handleFilterChange(); });
  byId('target-filter').addEventListener('change', () => { void handleFilterChange(); });
  byId('target-branch-filter').addEventListener('change', () => { void handleFilterChange(); });
  byId('source-filter').addEventListener('change', () => { void handleFilterChange(); });
  byId('merge-pending-filter').addEventListener('change', () => { void handleFilterChange(); });
  byId('cooldown-filter').addEventListener('change', () => { void handleFilterChange(); });
  byId('priority-filter').addEventListener('change', () => { void handleFilterChange(); });
  byId('priority-select').addEventListener('change', chooseSetting);
  byId('destination-select').addEventListener('change', chooseSetting);
  byId('confirm-plan-input').addEventListener('change', chooseSetting);
  byId('settings-button').addEventListener('click', () => { void changeSettings(); });
  byId('search-input').addEventListener('compositionstart', () => {
    wiState.searchComposing = true;
    cancelSearchTimer();
    beginUserListOperation();
  });
  byId('search-input').addEventListener('compositionend', () => {
    wiState.searchComposing = false;
    handleSearchInput();
  });
  byId('search-input').addEventListener('input', handleSearchInput);
  byId('edit-button').addEventListener('click', enterEdit);
  byId('user-comment-button').addEventListener('click', enterUserComment);
  byId('save-entry-button').addEventListener('click', saveEntry);
  byId('reload-edit-button').addEventListener('click', () => { void reloadEditFromLatest(); });
  byId('save-answer-button').addEventListener('click', () => { void saveAnswer(); });
  byId('answer-input').addEventListener('input', syncDetailMutationAvailability);
  byId('answer-input').addEventListener('keydown', event => {
    if (event.key !== 'Enter' || !(event.ctrlKey || event.metaKey) || event.isComposing || event.repeat) return;
    event.preventDefault();
    const button = byId('save-answer-button');
    button.focus();
    button.click();
  });
  byId('waiting-previous-button').addEventListener('click', () => { void moveWaiting(-1); });
  byId('waiting-next-button').addEventListener('click', () => { void moveWaiting(1); });
  byId('confirm-report-button').addEventListener('click', () => { void confirmReport(); });
  byId('rate-good-button').addEventListener('click', () => { void rateEntry('good'); });
  byId('rate-bad-button').addEventListener('click', () => { void rateEntry('bad'); });
  byId('save-user-comment-button').addEventListener('click', saveUserComment);
  byId('adopt-button').addEventListener('click', () => enterDecision('adopt'));
  byId('reject-button').addEventListener('click', () => enterDecision('reject'));
  byId('confirm-adopt-button').addEventListener('click', () => { void transitionDetail('adopt'); });
  byId('confirm-reject-button').addEventListener('click', () => { void transitionDetail('reject'); });
  byId('hold-button').addEventListener('click', () => { void transitionDetail('hold'); });
  byId('unhold-button').addEventListener('click', () => { void transitionDetail('unhold'); });
  byId('return-to-inbox-button').addEventListener('click', () => { void transitionDetail('return-to-inbox'); });
  byId('delete-button').addEventListener('click', openDeleteDialog);
  byId('create-kind').addEventListener('change', changeCreateKind);
  byId('create-question-type').addEventListener('change', updateCreateFields);
  byId('create-content').addEventListener('input', updateCreateFields);
  byId('create-choices').addEventListener('input', updateCreateChoices);
  byId('create-form').addEventListener('submit', createEntry);
  byId('create-form').addEventListener('input', () => { storeCreateDraft(); });
  byId('create-branch').addEventListener('input', updateCreateBranchChoices);
  byId('delete-form').addEventListener('submit', deleteEntry);
  attachDialogCloseHandlers('detail-dialog', 'detail-close-button', () => closeDetailDialog({read: true}));
  attachDialogCloseHandlers('create-dialog', 'create-close-button', closeCreateDialog);
  attachDialogCloseHandlers('delete-dialog', 'delete-close-button', () => closeDeleteDialog({read: true}));
}

let initialization = Promise.resolve();
const INITIAL_SUBSCRIBE_WAIT_MS = 300;
let initialLoadStarted = false;
let resolveFirstSubscription = () => {};
const firstSubscription = new Promise(resolve => { resolveFirstSubscription = resolve; });

function subscribeEvents() {
  connectEvents('wi', {
    subscribed: () => {
      if (!initialLoadStarted) {
        resolveFirstSubscription();
        void firstSubscription.then(() => initialization).then(() => {
          byId('connection-status').dataset.connected = 'true';
        });
        return;
      }
      void recheckPush();
      // 切れている間の`sync-ok`は届かない。続く失敗は、次の同期が知らせる。 pyfltr: allow-comment(判断の理由)
      setUpdateError('wi', 'sync');
      void initialization.then(async () => {
        await reloadFromExternalChange('reconnect');
        byId('connection-status').dataset.connected = 'true';
      });
    },
    error: () => {
      byId('connection-status').dataset.connected = 'false';

    },
    changed: (event) => {
      void initialization.then(() => reloadFromExternalChange('sse', event));
    },
    'web-push': () => { void recheckPush(); },
    'sync-error': () => {
      setUpdateError('wi', 'sync', 'WIを同期できません。', synchronizeAndLoad, {settle: true});
    },
    'sync-ok': () => {
      setUpdateError('wi', 'sync');
    },
  });
}

function initializeApp() {
  subscribeEvents();
  syncNotificationButton();
  initializePush();
  const subscribed = Promise.race([firstSubscription, new Promise(resolve => setTimeout(resolve, INITIAL_SUBSCRIBE_WAIT_MS))]);
  wiState.subscribed = subscribed.then(() => { initialLoadStarted = true; });
  initialization = Promise.all([loadEntries(), loadTargetRepos(), loadBranchRegistry()])
    .then(() => refreshKnownEntries({notify: false}))
    .catch((error) => {
      if (error.wiReason === undefined || readFailure(error.status) !== 'temporary') setGlobalError(error.message);
    });
}

async function init() {
  bindEvents();
  const detailBody = byId("detail-dialog-body");
  attachScrollEdges(detailBody, byId("detail-scroll-actions"), detailBody, {icons: true, scrollArea: () => scrollAreaOf(detailBody)});
  resyncWhenVisible(() => {
    refreshCooldownDisplays();
    return initialization.then(() => reloadFromExternalChange());
  });
  byId('detail-dialog').addEventListener('close', () => {
    delete byId('detail-more').dataset.answering;
    byId('detail-more').open = false;
  });
  restoreListFromUrl();
  initializeApp();
  await initialization;
  if (!detailRead.used) await restoreEntryFromUrl();
}

registerScreen('wi', {init});
