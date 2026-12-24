// WI詳細の操作の使用可否。 pyfltr: allow-comment
import {setBusy} from "./common.js";
import {byId, pendingDetailButton, wiState} from "./wi_state.js";
import {renderWaitingNavigation} from "./wi_waiting.js";

const DETAIL_ACTION_IDS = [
  'edit-button', 'user-comment-button', 'delete-button',
  'save-entry-button', 'save-answer-button', 'save-user-comment-button',
  'confirm-report-button',
  'adopt-button', 'reject-button', 'hold-button', 'unhold-button', 'return-to-inbox-button', 'priority-button',
  'confirm-adopt-button', 'confirm-reject-button'
];
let busyButton;

// 送信中に使えない欄は、元の状態を控えて戻さず、開いている項目に送信中の操作があるかから毎回決める。 pyfltr: allow-comment
// 控えた値を戻すと、応答を待たずに次の項目を操作した時に、送信中の「無効」が残る。 pyfltr: allow-comment
export function syncDetailMutationAvailability() {
  const pending = pendingDetailButton();
  if (busyButton !== pending) {
    if (busyButton) setBusy(busyButton, false);
    if (pending) setBusy(pending, true);
    busyButton = pending;
  }
  for (const container of [byId('detail-shell'), byId('delete-form')]) {
    container.setAttribute('aria-busy', String(pending !== undefined));
    for (const control of container.querySelectorAll('input, select, textarea, button')) {
      if (!control.classList.contains('dialog-close')) control.disabled = pending !== undefined && control !== pending;
    }
  }
  for (const id of pending ? [] : DETAIL_ACTION_IDS) {
    const button = byId(id);
    const userCommentUnavailable = id === 'save-user-comment-button' && wiState.currentEntry?.user_comment_editable !== true;
    const confirmUnavailable = id === 'confirm-report-button' && reportAwaitingReply(wiState.currentEntry);
    button.disabled = !button.hidden && (wiState.waitingMovePending || wiState.detailRefreshRequired || userCommentUnavailable ||
      confirmUnavailable);
  }
  byId('reload-edit-button').hidden = byId('edit-panel').hidden || !wiState.detailRefreshRequired;
  // 前後の項目への移動は、保存を止めた後にも使える。 pyfltr: allow-comment
  renderWaitingNavigation();
}

// 会話形式の報告で、最後の投稿がユーザーの返信（エージェントが未処理）の間は確認させない。 pyfltr: allow-comment
// 確認すると返信がエージェントの処理候補から外れるため。 pyfltr: allow-comment
export function reportAwaitingReply(entry) {
  if (entry?.report !== true || entry.thread !== true || !Array.isArray(entry.posts)) return false;
  const last = entry.posts.at(-1);
  return last?.author === 'user' && last.kind === 'answer';
}
