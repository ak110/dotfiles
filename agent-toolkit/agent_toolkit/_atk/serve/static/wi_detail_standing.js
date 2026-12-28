import {changedSettings, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {answerInputChanged, currentDetailMode, detailInputChanged} from "./wi_detail_inputs.js";
import {answerableEntry} from "./wi_detail_view.js";
import {restateFailure, setTextMessage} from "./wi_feedback.js";
import {stateLabel} from "./wi_list_render.js";
import {EDITABLE_STATES, MUTABLE_STATES, SETTABLE_STATES, byId, entryKey, repositoryName, wiState} from "./wi_state.js";
import {isUnanswered} from "./write_request.js";

// 開いている入力と、今の状態でも送れるか。`rewrites`は全文を置き換える入力で、描き直すとほかの変更を消す保存ができる。
// pyfltr: allow-comment(判断の理由)
export function openedInput() {
  const mode = currentDetailMode();
  if (mode === 'edit') return {mode, rewrites: true, label: '編集', sendable: ({state}) => EDITABLE_STATES.has(state)};
  if (mode === 'user-comment') return {mode, label: 'ユーザーコメントを保存', sendable: entry => entry.user_comment_editable === true};
  if (mode !== 'view') return {mode, label: byId('decision-heading').textContent, sendable: ({state}) => MUTABLE_STATES.has(state)};
  if (!answerInputChanged()) return null;
  return {mode, rewrites: wiState.currentEntry.thread !== true, label: '回答', sendable: answerableEntry};
}

export const settingText = (key, value) => {
  if (key === 'confirm_plan') return `「方針を確認してから進める」を${value ? 'オン' : 'オフ'}`;
  return `${key}を${key === 'target_repo' ? repositoryName(value, value, wiState.registeredRepos.names) : value}`;
};

const chosenText = () => {
  const chosen = wiState.currentEntry.kind === 'awi' ? Object.entries(changedSettings()) : [];
  return chosen.length ? `選んだ設定（${chosen.map(setting => settingText(...setting)).join('、')}）は反映していません。` : '';
};

export function noteLostSettings({state} = {}) {
  // `currentEntry`の状態は、一覧の読み直しが先に最新へ変える。 pyfltr: allow-comment(連動先)
  const {filename, state: read} = wiState.detailLatest.entry ?? wiState.currentEntry;
  if (SETTABLE_STATES.has(read) && !SETTABLE_STATES.has(state)) wiState.detailNews.settings = isUnanswered(filename) ? '' : chosenText();
  return wiState.detailNews.settings ?? '';
}

export const settledBy = ({available, moved = () => false, before}, latest) =>
  moved(latest) || !available(latest) && latest.state !== before.state && !MUTABLE_STATES.has(latest.state);

export const detailOutdated = () => {
  const {missing, unread, entry} = wiState.detailLatest;
  return Boolean(missing || unread || entry && entry.content !== wiState.currentEntry.content);
};

// 詳細を止めるかと、できない・止まる・消えたことの文は、最後に読んだ内容・開いている入力・断られた操作から、ここだけで決める。
// 文を別の所で足すと、状態が戻った後も残り、押せるボタンと食い違う。 pyfltr: allow-comment(判断の理由)
export function judgeDetail() {
  if (!wiState.currentEntry) return;
  const failure = wiState.operationFailures.find(item => item.refusal && item.target === entryKey(wiState.currentEntry));
  const {stopped, alert, info} = standing(wiState.currentEntry, failure?.refusal);
  wiState.detailRefreshRequired = stopped;
  syncDetailMutationAvailability();
  if (failure) restateFailure(failure, alert);
  show('detail-alert', failure ? '' : alert);
  show('detail-status', info);
}

function show(id, message) {
  const shown = wiState.dialogMessages.get(id);
  if (message ? shown?.message !== message : shown?.judged) setTextMessage(id, message, {judged: true});
}

function standing(entry, refusal) {
  const {missing, unread, entry: latest = entry} = wiState.detailLatest;
  const news = wiState.detailNews;
  const input = openedInput();
  const typed = detailInputChanged();
  if (missing) {
    return {stopped: true, info: '', alert: `項目が削除されました。${typed ? '入力は残っています。必要なら控えてから、' : ''}閉じるかほかの項目へ移ってください。${news.settings ?? ''}`};
  }
  // 結果を確かめていない保存は、届いた更新がその保存でも、同じ入力のまま押し直させる。 pyfltr: allow-comment(判断の理由)
  const asking = isUnanswered(entry.filename) && !(input?.mode === 'view' && entry.thread === true);
  const unable = Boolean(input) && !asking && !input.sendable(latest);
  const behind = Boolean(unread) || !asking && (!input || input.rewrites === true) && latest.content !== entry.content;
  const stopped = unable || behind;
  const settled = refusal && settledBy(refusal, latest);
  const unsaved = typed && !refusal?.saved;
  const state = stateLabel(latest.state);
  if (refusal && news.lostPost) refusal.lostPost = true;
  const lostPost = !(news.lostPost || refusal?.lostPost) ? '' :
    '編集していた自分の投稿は、外部で更新されたため、直すことも取り消すこともできません。' +
      (answerInputChanged() ? '書いた文は新しい投稿として送れます。' : '続きは新しい投稿で書いてください。');
  const unableText = `${state}へ移動したため${input?.label}できません。${typed ? '入力は残っています。必要なら控えてください。' : ''}`;
  let alert = '', info = '';
  if (settled) {
    const text = `${entry.filename}は、もう${latest.state === refusal.before.state ? refusal.settled : `${state}へ移っています`}。`;
    if (unsaved) alert = `${text}書いた内容は保存していません。必要なら、欄から控えてください。`;
    else if (refusal.moved?.(latest)) info = text;
    else alert = text;
  } else if (unable && !refusal) alert = unableText;
  else if (behind) {
    const recovery = input?.mode === 'edit' ? '本文をコピーして退避してください。最新の本文を読み込んでも添付の変更は残ります。' :
      `詳細を開き直して最新の内容を読み、操作をやり直してください。${typed ? '書きかけの入力は、「前回の書きかけを戻す」を押すと戻ります。' : ''}`;
    if (refusal || input) alert = (refusal ? refusal.reason : '外部で項目が更新されました。') + recovery;
  } else if (refusal) {
    const next = lostPost || (unable ? unableText : refusal.available(latest) ? `${input?.rewrites ? '' : '読んでから、'}もう一度操作してください。` :
      latest.awaiting_answer === true ? '増えた問いを読んで、回答してください。' :
        latest.state === refusal.before.state ? '' : `${state}へ移動したため、この操作はできません。`);
    alert = `${entry.filename}は読んだ後に更新されたため、まだ処理していません。${input?.rewrites ? '' : '最新の内容を表示しました。'}${next}` +
      (typed && !lostPost && !unable ? '書いた内容は残っています。' : '');
  } else if (news.updated && input) {
    alert = `外部で項目が更新されました。最新の内容を表示しました。${typed ? '書いた内容は残っています。' : ''}`;
  } else if (lostPost) info = lostPost;
  else if (news.moved === entry.state) info = `${entry.filename}は、もう${state}へ移っています。最新の内容を確かめてください。`;
  if (news.settings && !SETTABLE_STATES.has(latest.state) && (settled || refusal?.operation !== 'settings')) {
    alert += `${state}へ移動したため、${news.settings}`;
  }
  if (news.deleteClosed && !stopped) alert += '外部更新により削除確認を閉じました。詳細を確認し、削除操作をやり直してください。';
  return {stopped, info, alert: [alert, news.readFailure].filter(Boolean).join(' ')};
}
