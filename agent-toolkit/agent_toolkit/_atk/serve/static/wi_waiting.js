import {
  setBusy
} from "./common.js";
import {byId, wiState} from "./wi_state.js";
import {
  adoptDisplayedList, applyPagination, beginUserListOperation, endUserListOperation, loadEntriesAfterChange, shownListCount
} from "./wi_list.js";
import {
  api, deliverOperationFailure, deliverOperationMessage, resolveFailure
} from "./wi_feedback.js";
import {
  buildQuery, renderEntries
} from "./wi_list_render.js";
import {
  detailRead, displayEntry, focusLatestPost, reloadOpenDetailFromExternalChange
} from "./wi_detail.js";
import {syncDetailMutationAvailability} from "./wi_detail_controls.js";

export function renderWaitingNavigation() {
  const navigation = byId('waiting-navigation');
  const entry = wiState.currentEntry;
  navigation.hidden = wiState.displayMode !== 'waiting' || !entry;
  if (navigation.hidden) return;
  const index = wiState.entries.findIndex(item => item.filename === entry.filename);
  byId('waiting-progress').textContent = index < 0
    ? `判断待ち ${wiState.pagination.total_count}件（現在の項目は一覧の対象外）`
    : `判断待ち ${(wiState.currentPage - 1) * wiState.pagination.page_size + index + 1} / ${wiState.pagination.total_count}件`;
  const waitingFor = button => wiState.waitingMovePending && button.getAttribute('aria-busy') !== 'true';
  const [previous, next] = [byId('waiting-previous-button'), byId('waiting-next-button')];
  previous.disabled = Boolean(waitingFor(previous)) ||
    !(wiState.currentPage > 1 || wiState.entries.some(item => item.filename < entry.filename));
  next.disabled = Boolean(waitingFor(next)) ||
    !(wiState.currentPage < wiState.pagination.page_count || wiState.entries.some(item => item.filename > entry.filename));
}

async function waitingNeighbors(filename, direction) {
  const found = [];
  let payload;
  for (let page = 1; ; page += 1) {
    payload = await api(`/api/entries?${buildQuery(page).toString()}`);
    for (const entry of payload.entries) {
      if (direction > 0 ? entry.filename > filename : entry.filename < filename) found.push({entry, payload});
    }
    const passed = direction > 0 ? found.length > 0 : payload.entries.some(entry => entry.filename >= filename);
    if (passed || page >= (payload.pagination?.page_count || 1)) break;
  }
  return {found: direction > 0 ? found : found.reverse(), payload};
}

function applyWaitingList(payload) {
  wiState.entries = payload.entries;
  applyPagination(payload);
  adoptDisplayedList();
}

export async function moveWaiting(direction) {
  const origin = wiState.currentEntry;
  if (!origin || wiState.displayMode !== 'waiting' || wiState.waitingMovePending) return;
  const {visit} = detailRead;
  const button = byId(direction > 0 ? 'waiting-next-button' : 'waiting-previous-button');
  const stillCurrent = () => wiState.displayMode === 'waiting' && byId('detail-dialog').open &&
    detailRead.isCurrent(visit) && wiState.currentEntry?.filename === origin.filename;
  const listOperation = beginUserListOperation();
  setBusy(button, true);
  wiState.waitingMovePending = true;
  syncDetailMutationAvailability();
  resolveFailure('move');
  let failure = null;
  let exhausted = false;
  const shown = shownListCount();
  try {
    const {found, payload: lastPayload} = await waitingNeighbors(origin.filename, direction);
    for (const {entry, payload} of found) {
      let detail;
      try {
        detail = (await api(`/api/entries/${encodeURIComponent(entry.filename)}`)).entry;
      } catch (error) {
        if (error.status === 404) continue;
        throw error;
      }
      if (!stillCurrent()) return;
      applyWaitingList(payload);
      renderEntries(payload.warnings || []);
      wiState.detailOriginKey = detail.filename;
      displayEntry(detail);
      byId('detail-dialog-body').scrollTop = 0;
      if (!focusLatestPost()) byId('detail-dialog-body').focus();
      return;
    }
    if (!stillCurrent()) return;
    applyWaitingList(lastPayload);
    renderEntries(lastPayload.warnings || []);
    exhausted = true;
  } catch (error) {
    failure = error;
  } finally {
    setBusy(button, false);
    wiState.waitingMovePending = false;
    syncDetailMutationAvailability();
    endUserListOperation(listOperation);
    if (shownListCount() !== shown) void loadEntriesAfterChange({showLoading: false});
    if (detailRead.takePending()) void reloadOpenDetailFromExternalChange();
  }
  if (!stillCurrent()) return;
  if (exhausted) deliverOperationMessage(`判断待ちの${direction > 0 ? '後ろ' : '前'}に項目はありません。`);
  else if (failure) {
    deliverOperationFailure(failure, {key: 'move', prefix: `${button.textContent.trim()}移れませんでした。入力は残っています。 `});
  }
  if (document.activeElement === document.body) (button.disabled ? byId('detail-dialog-body') : button).focus();
}
