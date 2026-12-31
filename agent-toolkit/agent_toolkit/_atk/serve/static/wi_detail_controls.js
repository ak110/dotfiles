import {setBusy} from "./common.js";
import {answerInputChanged} from "./wi_detail_inputs.js";
import {byId, pendingDetailButton, preparingDetailMutation, wiState} from "./wi_state.js";
import {renderWaitingNavigation} from "./wi_waiting.js";

const DETAIL_ACTION_IDS = [
  'edit-button', 'user-comment-button', 'delete-button',
  'save-entry-button', 'save-answer-button', 'save-user-comment-button',
  'confirm-report-button',
  'adopt-button', 'reject-button', 'hold-button', 'unhold-button', 'return-to-inbox-button',
  'confirm-adopt-button', 'confirm-reject-button', 'settings-button', 'rate-good-button', 'rate-bad-button'
];
// 添付を読む間に書いた続きは、次の下書きに残すため受け付ける。 pyfltr: allow-comment(判断の理由)
const OPEN_WHILE_PREPARING = 'textarea, .attachment-list button, [id$="-attachment-button"], [id$="-attachment-input"]';
let busyButton;

export const savedDestination = entry => entry?.target_repo_id || entry?.target_repo || '';

export const AWI_SETTINGS = {
  target_repo: {saved: savedDestination, control: 'destination-select', property: 'value'},
  priority: {saved: entry => entry?.priority || 'normal', control: 'priority-select', property: 'value'},
  confirm_plan: {saved: entry => entry?.confirm_plan === true, control: 'confirm-plan-input', property: 'checked'}
};

// 欄の値と読んだ内容の差から推測すると、ほかの担当の変更を、選んだ設定と取り違える。 pyfltr: allow-comment(判断の理由)
export const changedSettings = (entry = wiState.currentEntry, chosen = wiState.detailChosen) =>
  Object.fromEntries(Object.entries(chosen).filter(([key, value]) => value !== AWI_SETTINGS[key].saved(entry)));

export function chooseSetting({target}) {
  const [key, {property}] = Object.entries(AWI_SETTINGS).find(([, {control}]) => control === target.id);
  wiState.detailChosen[key] = target[property];
  wiState.detailChosen = changedSettings();
  syncDetailMutationAvailability();
}

export function syncDetailMutationAvailability() {
  const pending = pendingDetailButton();
  const preparing = preparingDetailMutation();
  if (busyButton !== pending) {
    if (busyButton) setBusy(busyButton, false);
    if (pending) setBusy(pending, true);
    busyButton = pending;
  }
  for (const container of [byId('detail-shell'), byId('delete-form')]) {
    container.setAttribute('aria-busy', String(pending !== undefined));
    for (const control of container.querySelectorAll('input, select, textarea, button')) {
      if (control.classList.contains('dialog-close')) continue;
      control.disabled = pending !== undefined && control !== pending && !(preparing && control.matches(OPEN_WHILE_PREPARING));
    }
  }
  for (const id of pending ? [] : DETAIL_ACTION_IDS) {
    const button = byId(id);
    const userCommentUnavailable = id === 'save-user-comment-button' && wiState.currentEntry?.user_comment_editable !== true;
    const confirmUnavailable = id === 'confirm-report-button' && reportAwaitingReply(wiState.currentEntry);
    const unchanged = id === 'settings-button' && Object.keys(changedSettings()).length === 0;
    button.disabled = !button.hidden && (wiState.waitingMovePending || wiState.detailRefreshRequired || userCommentUnavailable ||
      confirmUnavailable || unchanged);
  }
  emphasizeAnswerAction();
  byId('reload-edit-button').hidden = byId('edit-panel').hidden || !wiState.detailRefreshRequired;
  byId('detail-alert').dataset.pinned = byId('reload-edit-button').hidden ? '' : 'compact';
  renderWaitingNavigation();
}

// 書いた返信が残る間は確認できないので、その時に押せる方だけを主な操作の見た目にする。 pyfltr: allow-comment(判断の理由)
function emphasizeAnswerAction() {
  const confirm = byId('confirm-report-button');
  const entry = wiState.currentEntry;
  const confirming = !confirm.hidden && !reportAwaitingReply(entry) && !(entry.thread === true && answerInputChanged());
  confirm.className = confirming ? 'button-primary' : 'button-secondary';
  byId('save-answer-button').className = confirming ? 'button-secondary' : 'button-primary';
}

// 会話形式の報告で、最後の投稿がユーザーの返信（エージェントが未処理）の間と、調べている担当が最後の返事を書く前は確認させない。
// 確認すると返信がエージェントの処理候補から外れるため。 pyfltr: allow-comment(判断の理由)
export function reportAwaitingReply(entry) {
  return userReplyPending(entry) || replyUnfinished(entry);
}

export function reportWaitText(entry) {
  if (userReplyPending(entry)) return '返信への返事を待っているため確認できません。';
  if (!replyUnfinished(entry)) return '';
  const replied = entry.thread === true && entry.posts?.some(post => post.author === 'user');
  return `${replied ? '確認済みです。' : ''}エージェントが調べています。最後の返事が届くと${replied ? 'もう一度' : ''}確認できます。`;
}

function replyUnfinished(entry) {
  return entry?.report === true && entry.reply_unfinished === true && entry.unconfirmed_reply !== true;
}

function userReplyPending(entry) {
  if (entry?.report !== true || entry.thread !== true || !Array.isArray(entry.posts)) return false;
  const last = entry.posts.at(-1);
  return last?.author === 'user' && last.kind === 'answer';
}
