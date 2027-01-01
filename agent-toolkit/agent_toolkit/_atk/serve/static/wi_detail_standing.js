import {changedSettings, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {answerInputChanged, currentDetailMode, detailInputChanged} from "./wi_detail_inputs.js";
import {answerableEntry} from "./wi_detail_view.js";
import {dropFailures, restateFailure, setTextMessage} from "./wi_feedback.js";
import {stateLabel} from "./wi_list_render.js";
import {EDITABLE_STATES, MUTABLE_STATES, SETTABLE_STATES, byId, entryKey, repositoryName, wiState} from "./wi_state.js";
import {isUnanswered} from "./write_request.js";

// 入力の種類ごとの、今の状態でも送れるか。`rewrites`は全文を置き換える入力で、描き直すとほかの変更を消す保存ができる。
// pyfltr: allow-comment(判断の理由)
export function inputOf(mode, entry, latest = entry) {
  if (mode === 'edit') return {mode, rewrites: true, label: '編集', sendable: ({state}) => EDITABLE_STATES.has(state)};
  if (mode === 'user-comment') return {
    mode, rewrites: entry.user_comment !== latest.user_comment, label: 'ユーザーコメントを保存',
    sendable: current => current.user_comment_editable === true
  };
  if (mode !== 'view') return {mode, label: mode === 'decide-adopt' ? '採用' : '却下', sendable: ({state}) => MUTABLE_STATES.has(state)};
  return {mode, rewrites: entry.thread !== true, label: '回答', sendable: answerableEntry};
}

export function openedInput(latest = wiState.detailLatest.latest) {
  const mode = currentDetailMode();
  return mode !== 'view' || answerInputChanged() ? inputOf(mode, wiState.currentEntry, latest) : null;
}

export const settingText = (key, value) => {
  if (key === 'confirm_plan') return `「方針を確認してから進める」を${value ? 'オン' : 'オフ'}`;
  return `${key}を${key === 'target_repo' ? repositoryName(value, value, wiState.registeredRepos.names) : value}`;
};

export const settledBy = ({available, moved = () => false, before}, latest) =>
  moved(latest) || !available(latest) && latest.state !== before.state && !MUTABLE_STATES.has(latest.state);

export const detailOutdated = () => {
  const {missing, unread, latest} = wiState.detailLatest;
  return Boolean(missing || unread || latest && latest.content !== wiState.currentEntry.content);
};

// ページへ移した知らせは、開き直した詳細の判定に使わない。 pyfltr: allow-comment(判断の理由)
export const detailResult = () => wiState.operationFailures.find(({result, dialog, target}) =>
  result && dialog && target === entryKey(wiState.currentEntry));

export function dropDetailResult() {
  const shown = detailResult();
  if (shown) dropFailures(failure => failure === shown);
}

// 次の操作や別の入力の判定から、前の結果を外す。書いた内容か選んだ設定が残る失敗と、見る間がなかった失敗（`unseen`）は、起きたことだけを残す。
// 消すと、次の操作が成功して詳細が閉じた時に、それが送られていないことに気付けない。 pyfltr: allow-comment(判断の理由)
export function retireDetailResult({unseen = false} = {}) {
  const shown = detailResult();
  const unsent = shown?.result.setting ? Object.keys(changedSettings()).length > 0 : shown?.result.typed;
  if (!shown?.message || !unseen && (!unsent || shown.result.saved)) return dropDetailResult();
  const {fact, page} = shown.result;
  shown.result = null;
  return restateFailure(shown, fact, page);
}

function decideShown() {
  const entry = wiState.currentEntry;
  const input = openedInput();
  return decideDetail({
    entry, ...wiState.detailLatest, input, typed: detailInputChanged(), news: wiState.detailNews, result: detailResult()?.result,
    chosen: wiState.detailChosen, chosenSent: wiState.detailChosenSent, dismissed: wiState.detailDismissed,
    // 結果を確かめていない保存は、届いた更新がその保存でも、同じ入力のまま押し直させる。 pyfltr: allow-comment(判断の理由)
    asking: isUnanswered(entry.filename) && !(input?.mode === 'view' && entry.thread === true)
  });
}

export function judgeDetail() {
  if (!wiState.currentEntry) return {};
  const failure = detailResult();
  if (failure?.result.kind === 'conflict' && wiState.detailNews.lostPost) failure.result.lostPost = true;
  const decided = decideShown();
  if (decided.told !== wiState.detailDismissed) wiState.detailDismissed = '';
  wiState.detailRefreshRequired = decided.stopped;
  syncDetailMutationAvailability();
  if (failure) restateFailure(failure, decided.alert, decided.page);
  show('detail-alert', failure ? '' : decided.alert);
  show('detail-status', decided.info);
  return decided;
}

// ×で閉じた後は、残った材料から出る案内も、変わるまで出さない。 pyfltr: allow-comment(判断の理由)
export function dismissDetailNotice() {
  wiState.detailNews = {};
  if (byId('detail-alert').hidden) wiState.detailDismissed = decideShown().told;
}

function show(id, message) {
  const shown = wiState.dialogMessages.get(id);
  if (message ? shown?.message !== message : shown?.judged) setTextMessage(id, message, {judged: true});
}

// 詳細を止めるかと、できない・止まる・消えたことの文は、渡した材料（最後の操作の結果・開いている入力と選んだ設定・最後に届いた内容・届いた知らせと×で閉じた案内）だけから決める。
// 文を別の所で足すと、状態が戻った後も残り、押せるボタンと合わない。 pyfltr: allow-comment(判断の理由)
export function decideDetail({
  entry, entry: {filename}, latest = entry, missing, unread, input, typed, chosen, chosenSent, asking, result, news = {}, dismissed
}) {
  const state = stateLabel(latest.state);
  const conflict = result?.kind === 'conflict';
  const doubtful = result?.uncertain === true;
  const cannot = Boolean(input) && !input.sendable(latest);
  const behind = Boolean(unread) || !asking && (!input || input.rewrites === true) && latest.content !== entry.content;
  const stopped = Boolean(missing) || cannot && !asking || behind;
  const keep = typed ? '入力は残っています。必要なら控えてください。' : '';
  const moved = !missing && !unread && result?.moved?.(latest) === true;
  const settled = moved || !missing && !unread && conflict && settledBy(result, latest);
  const written = typed && result?.typed && !result.saved;
  const changes = entry.kind === 'awi' ? Object.entries(changedSettings(latest, chosen)) : [];
  const settings = changes.map(change => settingText(...change)).join('、');
  const unapplied = !settings || !missing && SETTABLE_STATES.has(latest.state) ? '' :
    `選んだ設定（${settings}）${asking || doubtful || chosenSent ? 'が反映されたかは確かめられていません' : 'は反映していません'}。`;
  const lostPost = !(news.lostPost || result?.lostPost) ? '' :
    '元の投稿は編集・取消できません。' +
      (typed && input?.mode === 'view' ? '新しい投稿として送れます。' : '続きは新しい投稿で書いてください。');
  const recovery = input?.mode === 'edit' ? '本文をコピーして退避してください。最新の本文を読み込んでも添付の変更は残ります。' :
    `詳細を開き直して最新の内容を読み、操作をやり直してください。${typed ? '書きかけの入力は、「前回の書きかけを戻す」を押すと戻ります。' : ''}` +
      (settings && '設定は選び直してください。');
  // 結果が分からない保存は、届いた更新がその保存でありうるため、外部の更新と言い切らない。 pyfltr: allow-comment(判断の理由)
  const renewed = !news.updated || !input ? '' :
    `${asking || doubtful || result?.saved ? '' : '外部で'}項目が更新されました。最新の内容を表示しました。`;
  const barred = latest.awaiting_answer === true ? '増えた問いを読んで、回答してください。' :
    latest.state === result?.before.state ? '' : `${state}へ移動したため、この操作はできません。`;

  let lead = conflict || !result ? '' : result.fact;
  let guide = '';
  let page;
  if (settled) lead = `${filename}は、もう${latest.state === result.before.state ? result.settled : `${state}へ移っています`}。`;
  else if (conflict && !missing && !behind) {
    lead = `${filename}は読んだ後に更新されたため、${doubtful ? '今回の操作は' : 'まだ'}処理していません。` +
      (input?.rewrites ? '' : '最新の内容を表示しました。') +
      (doubtful ? '前の操作が反映されたかを確かめてください。' : '');
  }
  // 上から先に当たる1つだけを案内する。操作と入力の案内が並ぶと、できることとできないことの両方を示す。 pyfltr: allow-comment(判断の理由)
  if (missing) {
    page = `${filename}は削除されたため表示できません。${lead}${unapplied}`;
    guide = `項目が削除されました。${typed ? '入力は残っています。必要なら控えてから、' : ''}閉じるかほかの項目へ移ってください。`;
  } else if (settled && written && (cannot || !behind)) {
    guide = `書いた内容${doubtful ? 'が保存されたかは確かめられていません' : 'は保存していません'}。必要なら、欄から控えてください。`;
  } else if (cannot && (typed || !settled && news.moved !== entry.state)) {
    const refused = written && (result.inputMode || 'view') === input.mode && !conflict && !doubtful && !settled && latest.state !== result.before.state;
    if (refused) lead = '';
    guide = `${state}へ移動したため${input.label}できません${refused ? 'でした' : ''}。${keep}`;
  } else if (behind) {
    if (!news.refreshing) guide = (conflict ? result.fact : `${lead}外部で項目が更新されました。`) + recovery;
    lead = '';
  } else if (conflict && !settled && !doubtful && !lostPost && result.operation === 'answer' && result.before.thread && result.available(latest)) {
    lead = `${filename}は未送信です。更新を読み、再送してください。`;
  } else if (conflict && !settled) {
    guide = lostPost || (!result.available(latest) ? barred : doubtful ? '反映されていなければ、もう一度操作してください。' :
      `${input?.rewrites ? '' : '読んでから、'}もう一度操作してください。`) + (typed ? '書いた内容は残っています。' : '');
  } else if (result && !settled) {
    if (!result.available(latest)) guide = barred + (result.typed ? keep : '');
    else if (result.checked) guide = `今の内容を確かめ、反映されていなければもう一度操作してください。${renewed}`;
    else [lead, guide, page] = [result.text, renewed && ` ${renewed}`, result.page];
  } else if (!result && renewed) guide = `${renewed}${typed ? '書いた内容は残っています。' : ''}`;

  const known = moved && !guide;
  let alert = known ? '' : lead + guide;
  let info = known ? lead : '';
  if (lostPost && !guide.includes(lostPost)) info += lostPost;
  if (!alert && !info && news.moved === entry.state) info = `${filename}は、もう${state}へ移っています。最新の内容を確かめてください。`;
  if (news.arrived) info += 'エージェントの新しい投稿が届きました。';
  if (unapplied) alert += (missing || (alert + info).includes(`${state}へ移`) ? '' : `${state}へ移動したため、`) + unapplied;
  if (news.deleteClosed && !stopped) alert += `外部更新により削除確認を閉じました。${result ? '' : '詳細を確認し、削除操作をやり直してください。'}`;
  alert = [alert, news.readFailure].filter(Boolean).join(' ');
  const told = JSON.stringify([alert, behind && latest.content]);
  return {stopped, info, page, told, alert: !result && told === dismissed ? '' : alert};
}
