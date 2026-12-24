import {initializePush, recheckPush} from "./wi_push.js";
import {
  beginUserListOperation, cancelSearchTimer, clearFilters, enableNotifications, endUserListOperation,
  isCurrentUserListOperation, loadBranchRegistry, loadEntries, loadTargetRepos, movePage, prepareOtherLists, refreshKnownEntries,
  showKeptList, syncNotificationButton
} from "./wi_list.js";
import {
  SERVE_HOST, WI_ROOT, beginOperation, bindSearchScopeTooltip, connectEvents, diagnostic, notifyDelayMs, readFailure, resyncWhenVisible, attachScrollEdges, recordUpdateSuccess, setUpdateError
} from "./common.js";
import {bindCopyButton} from "./copy_button.js";
import {
  api, closeOperationNotice, keepOperationNoticeSpace, resolveFailure, runPending, setGlobalError, showCopyFailure
} from "./wi_feedback.js";
import {
  byId, wiState
} from "./wi_state.js";
import {
  refreshCooldownDisplays, setDisplayMode
} from "./wi_list_render.js";
import {
  closeDeleteDialog, closeDetailDialog, closeIdleDetailForNotification, detailRead, reloadOpenDetailFromExternalChange,
  restoreEntryFromUrl
} from "./wi_detail.js";
import {
  enterDecision, enterEdit, enterUserComment, reloadEditFromLatest
} from "./wi_detail_inputs.js";
import {
  syncPriorityButton
} from "./wi_detail_view.js";
import {syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {
  changeCreateKind, clearCreateTargetError, closeCreateDialog, createEntry, openCreateDialog, storeCreateDraft, updateCreateBranchChoices,
  updateCreateChoices, updateCreateFields
} from "./wi_create.js";
import {
  changePriority, confirmReport, deleteEntry, openDeleteDialog, saveAnswer, saveEntry, saveUserComment, transitionDetail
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
  // 所要は「今すぐ同期」の押下から、同期後の一覧の再描画までを1件の操作として残す。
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
      await loadTargetRepos({timing});
      await loadBranchRegistry({timing});
      if (!isCurrentUserListOperation(operation)) return;
      await loadEntries({announce: true, timing});
      if (!isCurrentUserListOperation(operation)) return;
      if (syncFailure) setGlobalError(`${syncFailure.outcomeUnknown || syncFailure.message.includes('Git同期に失敗しました') ? '' : 'Git同期に失敗しました。 '}${syncFailure.message}`, 'sync');
    }));
  } finally {
    endUserListOperation(operation);
    measured.end(syncFailed ? 'error' : 'ok');
  }
}

async function handleFilterChange({reloadRepos = false, mode = 'search'} = {}) {
  cancelSearchTimer();
  const operation = beginUserListOperation();
  setDisplayMode(mode);
  wiState.currentPage = 1;
  wiState.pagination.page = 1;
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
// 所要は契機の受信から再読込の表示完了までを1件の操作として残し、まとめた要求は最初の受信時刻から測る。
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
  // 通知用の既知集合の更新は表示に関わらないため待たず、取得の記録だけを同じ操作へ対応付ける。
  void refreshKnownEntries({notify: true, timing}).catch(() => {});
  if (wiState.userListOperation) {
    wiState.externalListReloadPending = true;
    return;
  }
  await (loadTargetRepos({timing}));
  if (wiState.userListOperation) {
    wiState.externalListReloadPending = true;
    return;
  }
  await (loadEntries({announce: false, showLoading: false, timing}));
  void prepareOtherLists();
  await (reloadOpenDetailFromExternalChange({timing}));
}

function attachDialogCloseHandlers(dialogId, closeButtonId, close) {
  const dialog = byId(dialogId);
  byId(closeButtonId).addEventListener('click', close);
  dialog.querySelector('[id$="-cancel-button"]')?.addEventListener('click', close);
  dialog.addEventListener('cancel', event => {
    event.preventDefault();
    close();
  });
}

function handleFocusIn(event) {
  if (!byId('operation-notice').contains(event.target)) wiState.lastFocusedElement = event.target;
  wiState.refreshFocusRequested = false;
}

function handleSearchInput(event) {
  cancelSearchTimer();
  const operation = beginUserListOperation();
  if (wiState.searchComposing || event?.isComposing) return;
  setDisplayMode('search', {openOptions: false});
  wiState.currentPage = 1;
  wiState.pagination.page = 1;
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

function bindEvents() {
  document.addEventListener('focusin', handleFocusIn);
  document.addEventListener('atk-repository-settings-change', () => {
    void initialization.then(() => Promise.all([loadBranchRegistry(), reloadFromExternalChange()]));
  });
  globalThis.addEventListener?.('popstate', () => { void restoreEntryFromUrl(); });
  document.addEventListener('atk-notification-target-will-open', closeIdleDetailForNotification);
  keepOperationNoticeSpace();
  byId('operation-notice-close-button').addEventListener('click', closeOperationNotice);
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
  byId('create-target').addEventListener('change', () => {
    clearCreateTargetError();
    updateCreateBranchChoices();
  });
  byId('create-button').addEventListener('click', event => openCreateDialog(event.currentTarget));
  byId('empty-create-button').addEventListener('click', event => openCreateDialog(event.currentTarget));
  byId('clear-filters-button').addEventListener('click', handleClearFilters);
  byId('empty-clear-button').addEventListener('click', () => clearFilters({mode: 'search'}));
  // pyfltr: allow-comment 通常表示と判断待ちは検索語を使わないため、切り替えで検索欄を空にする。他の条件は条件検索へ戻った時のために保つ。
  byId('wi-mode-normal').addEventListener('change', () => {
    byId('search-input').value = '';
    void handleFilterChange({mode: 'normal'});
  });
  byId('wi-mode-search').addEventListener('change', () => {
    void handleFilterChange();
  });
  // pyfltr: allow-comment 入力で条件検索へ移った後に条件検索を選び直したら、条件の欄を開く。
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
  byId('priority-select').addEventListener('change', () => { syncPriorityButton(); syncDetailMutationAvailability(); });
  byId('priority-button').addEventListener('click', () => { void changePriority(); });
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
    // 保存中は回答欄を無効にするため、フォーカスが外れないようボタンへ移す。 pyfltr: allow-comment
    button.focus();
    button.click();
  });
  byId('waiting-previous-button').addEventListener('click', () => { void moveWaiting(-1); });
  byId('waiting-next-button').addEventListener('click', () => { void moveWaiting(1); });
  byId('confirm-report-button').addEventListener('click', () => { void confirmReport(); });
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
  byId('create-branch').addEventListener('change', () => { delete byId('create-branch').dataset.wanted; });
  byId('delete-form').addEventListener('submit', deleteEntry);
  attachDialogCloseHandlers('detail-dialog', 'detail-close-button', () => closeDetailDialog({read: true}));
  attachDialogCloseHandlers('create-dialog', 'create-close-button', closeCreateDialog);
  attachDialogCloseHandlers('delete-dialog', 'delete-close-button', () => closeDeleteDialog({read: true}));
}

let initialization = Promise.resolve();
// 初期取得はサーバーが購読を登録した合図（`subscribed`）の後に始める。登録後の変更は通知で届くため、
// 最初の接続では全件を読み直さない。初期取得を始めた後に登録された接続と再接続では、その間の変更を
// 取りこぼさないよう読み直す。
const INITIAL_SUBSCRIBE_WAIT_MS = 300;
let initialLoadStarted = false;
let resolveFirstSubscription = () => {};
const firstSubscription = new Promise(resolve => { resolveFirstSubscription = resolve; });

// 無通信の検知、再接続とbfcacheの前後の接続の開閉は共通モジュールが担う。
let syncFailures = 0;
function subscribeEvents() {
  return connectEvents('/api/events', {
    subscribed: () => {
      if (!initialLoadStarted) {
        resolveFirstSubscription();
        void firstSubscription.then(() => initialization).then(() => {
          byId('connection-status').dataset.connected = 'true';
        });
        return;
      }
      void recheckPush();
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
      syncFailures += 1;
      if (syncFailures >= 2) setUpdateError('wi', 'sync', 'WIを同期できません。', synchronizeAndLoad);
    },
    'sync-ok': () => {
      syncFailures = 0;
      recordUpdateSuccess('wi', 'sync');
    },
  });
}

function initializeApp() {
  subscribeEvents();
  syncNotificationButton();
  initializePush();
  // 購読を確立できない場合も初期表示を遅らせすぎないよう、待つのは短い上限までとする。
  const subscribed = Promise.race([firstSubscription, new Promise(resolve => setTimeout(resolve, INITIAL_SUBSCRIBE_WAIT_MS))]);
  initialization = subscribed
    .then(() => {
      initialLoadStarted = true;
      return Promise.all([loadEntries(), loadTargetRepos(), loadBranchRegistry()]);
    })
    .then(() => refreshKnownEntries({notify: false}))
    .catch((error) => {
      // 一時的な取得の失敗は、画面の上の帯が知らせて自動でやり直す。 pyfltr: allow-comment
      if (error.wiReason === undefined || readFailure(error.status) !== 'temporary') setGlobalError(error.message);
    });
}

async function init() {
  bindEvents();
  const detailBody = byId("detail-dialog-body");
  attachScrollEdges(detailBody, byId("detail-scroll-actions"), detailBody, {icons: true});
  resyncWhenVisible(() => {
    refreshCooldownDisplays();
    return initialization.then(() => reloadFromExternalChange());
  });
  const compact = window.matchMedia('(width <= 700px)');
  const resetDetailActions = () => {
    const more = byId('detail-more');
    more.open = more.dataset.answering !== 'true' && !compact.matches;
  };
  compact.addEventListener('change', resetDetailActions);
  byId('detail-dialog').addEventListener('close', () => {
    delete byId('detail-more').dataset.answering;
    resetDetailActions();
  });
  resetDetailActions();
  document.addEventListener('focusin', handleFocusIn);
  initializeApp();
  await initialization;
  // 初期取得中のユーザー操作で変わったURLを復元すると、回答保存中の詳細を再選択してしまう。
  if (!detailRead.used) await restoreEntryFromUrl();
}

registerScreen('wi', {init});
