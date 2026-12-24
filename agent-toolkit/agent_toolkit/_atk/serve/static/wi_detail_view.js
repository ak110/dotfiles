// WI詳細の本文と、項目の状態で決まる操作の表示。 pyfltr: allow-comment
import {resetCopyButton} from "./copy_button.js";
import {REFERENCE, attachmentUrl} from "./wi_attachments.js";
import {detailRead} from "./wi_detail.js";
import {reportAwaitingReply, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {editAttachments, enterAnswerEdit} from "./wi_detail_inputs.js";
import {setFieldError} from "./wi_feedback.js";
import {entryStateText} from "./wi_list_render.js";
import {renderMetadata} from "./wi_metadata.js";
import {linkWiReferences} from "./wi_reference.js";
import {
  DELETABLE_STATES, EDITABLE_STATES, MUTABLE_STATES, PROCESSABLE_STATES, TERMINAL_STATES, byId, wiState
} from "./wi_state.js";

function renderAttachmentReferences(content, entry) {
  const attachments = new Map((entry.attachments ?? []).map(item => [item.name, item]));
  if (attachments.size === 0) return;
  const walker = document.createTreeWalker(content, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    if (node.parentElement.closest('a, pre')) continue;
    const fragment = document.createDocumentFragment();
    let offset = 0;
    for (const match of node.data.matchAll(REFERENCE)) {
      const item = attachments.get(match[1]);
      if (!item) continue;
      fragment.append(node.data.slice(offset, match.index));
      const href = attachmentUrl(entry.filename, item.name);
      if (item.image) {
        const image = document.createElement('img');
        image.src = href;
        image.alt = item.name;
        image.loading = 'lazy';
        fragment.append(image);
      } else {
        const link = document.createElement('a');
        link.href = href;
        link.download = item.name;
        link.textContent = `${item.name} をダウンロード`;
        fragment.append(link);
      }
      offset = match.index + match[0].length;
    }
    if (offset > 0) {
      fragment.append(node.data.slice(offset));
      node.replaceWith(fragment);
    }
  }
}

function hasPreviousAnswer(entry) {
  return entry?.thread === true && entry.posts?.at(-1)?.author === 'agent' &&
    entry.posts.some(post => post.author === 'user' && post.kind === 'answer');
}

// 直せるのは、エージェントの次の投稿がまだない最後の投稿だけ。 pyfltr: allow-comment
function showAnswerEditControl(content, entry) {
  if (entry.thread !== true || entry.answer_editable !== true) return;
  const header = Array.from(content.querySelectorAll('.uwi-thread > .uwi-post')).at(-1)?.querySelector('.uwi-post-header');
  if (!header) return;
  const button = document.createElement('button');
  button.id = 'edit-answer-button';
  button.hidden = true;
  button.type = 'button';
  button.className = 'button-secondary';
  button.textContent = '編集';
  button.setAttribute('aria-label', `この${answerWord(entry)}を編集`);
  button.addEventListener('click', enterAnswerEdit);
  header.append(button);
}

export function renderDetailView(entry, part) {
  if (part === byId && byId('detail-filename').textContent !== entry.filename) resetCopyButton(byId('detail-copy'));
  part('detail-filename').textContent = entry.filename;
  const status = part('detail-state');
  status.dataset.state = entry.state;
  status.textContent = entryStateText(entry);
  part('detail-view').hidden = false;
  const content = part('detail-content');
  content.innerHTML = entry.body_html ?? entry.content_html ?? '';
  if (entry.source === 'process-loop' && entry.kind === 'uwi') {
    for (const item of content.querySelectorAll('li')) {
      const text = item.firstChild;
      if (text?.nodeType === Node.TEXT_NODE) {
        text.data = text.data.replace(/^エージェントが代われない理由: \[出所: なし\] /, 'エージェントが代われない理由: ');
      }
    }
  }
  if (entry.kind === 'uwi') {
    for (const heading of content.querySelectorAll('h1, h2, h3')) {
      if (heading.textContent.trim() !== '回答') continue;
      const next = heading.nextElementSibling;
      if (!next || next.matches('h1, h2, h3')) heading.remove();
    }
  }
  renderAttachmentReferences(content, entry);
  linkWiReferences(content, entry);
  if (part === byId) showAnswerEditControl(content, entry);
  renderMetadata(entry, part('detail-metadata'));
}

// 優先度の欄を選び直した時の、開いた対象の印と保存値。 pyfltr: allow-comment
let shownPriority = {visit: null, value: ''};

export function setDetailMode(mode) {
  const editing = mode === 'edit';
  const commenting = mode === 'user-comment';
  const decisionAction = mode === 'decide-adopt' ? 'adopt' : mode === 'decide-reject' ? 'reject' : '';
  const mutating = editing || commenting || decisionAction !== '';
  const processable = wiState.currentEntry && PROCESSABLE_STATES.has(wiState.currentEntry.state);
  const mutable = wiState.currentEntry && MUTABLE_STATES.has(wiState.currentEntry.state);
  const deletable = wiState.currentEntry && DELETABLE_STATES.has(wiState.currentEntry.state);
  const held = wiState.currentEntry?.state === 'hold';
  const terminal = wiState.currentEntry && TERMINAL_STATES.has(wiState.currentEntry.state);
  byId('edit-panel').hidden = !editing;
  if (!editing) editAttachments.reset();
  byId('cancel-detail-edit-button').hidden = !editing;
  // 回答できるUWIは閲覧中から回答欄を表示し、回答と他の操作を切り替えなしで行えるようにする。 pyfltr: allow-comment
  // スレッド形式のUWIは閉じた後も返信でき、返信するとinboxへ戻る。 pyfltr: allow-comment
  const answering = !mutating && answerableEntry(wiState.currentEntry);
  const thread = wiState.currentEntry?.thread === true;
  const editingAnswer = answering && wiState.editingPostId !== '';
  // pyfltr: allow-comment 回答を求めない報告は確認の操作を出し、確認で採用済みへ移す。スレッド形式の報告には返信もできる。
  const report = wiState.currentEntry?.report === true;
  const word = answerWord(wiState.currentEntry);
  byId('answer-panel').hidden = !answering;
  if (answering) renderAnswerChoices(wiState.currentEntry);
  byId('answer-panel').setAttribute('aria-label', report ? '報告の確認' : word === '返信' ? '返信' : '質問への回答');
  byId('answer-row').hidden = report && !thread;
  const posted = hasPreviousAnswer(wiState.currentEntry) || wiState.currentEntry?.answer_editable === true;
  byId('answer-input').placeholder = posted && !editingAnswer ? `新しい${word}を入力` : `${word}を入力`;
  byId('save-answer-button').textContent = thread ? '送信' : `${word}を保存`;
  const answered = wiState.currentEntry?.answered === true;
  byId('answer-input').required = !answered && !report;
  byId('answer-clear-hint').hidden = thread ? !editingAnswer : !answered;
  byId('answer-clear-hint').textContent = thread
    ? `最後の${word}を書き換えています。空にして送信すると取り消せます。`
    : '空にして保存すると未回答に戻ります。';
  byId('answer-attachment-button').hidden = !thread;
  byId('cancel-answer-edit-button').hidden = !editingAnswer;
  const editAnswer = byId('edit-answer-button');
  if (editAnswer) editAnswer.hidden = !answering || editingAnswer;
  const waiting = wiState.displayMode === 'waiting' && answering;
  const confirmable = confirmableEntry(wiState.currentEntry);
  byId('save-answer-button').hidden = report && !thread;
  byId('confirm-report-button').hidden = !answering || !confirmable;
  const choices = byId('answer-choices');
  choices.hidden = Array.from(choices.children).every(button => button.hidden);
  // 会話形式の報告は事後承認と同じ形にし、閉じる選択は選択肢と同じ見た目、保存ボタンを主操作にする。 pyfltr: allow-comment
  // 入力欄のない以前の形式の報告は、確認だけが主操作になる。 pyfltr: allow-comment
  byId('confirm-report-hint').hidden = !answering || !mutable || !reportAwaitingReply(wiState.currentEntry);
  byId('confirm-report-button').className = confirmable && thread ? 'button-secondary' : 'button-primary';
  // 連続回答では本文の読取領域を確保する。編集・状態操作は詳細を閉じて通常/検索表示から行える。 pyfltr: allow-comment
  document.querySelector('.detail-footer-left').hidden = waiting;
  document.querySelector('.detail-footer-right').hidden = waiting;
  byId('user-comment-panel').hidden = !commenting;
  // 採否のメモは採用・却下の操作モードでだけ表示し、閲覧中の本文とユーザーコメントの欄から分ける。 pyfltr: allow-comment
  byId('decision-panel').hidden = decisionAction === '';
  byId('decision-panel').dataset.action = decisionAction;
  if (decisionAction) byId('decision-heading').textContent = decisionAction === 'adopt' ? '採用' : '却下';
  byId('edit-button').hidden = mutating || !wiState.currentEntry || !EDITABLE_STATES.has(wiState.currentEntry.state);
  byId('user-comment-button').hidden = mutating || wiState.currentEntry?.user_comment_editable !== true;
  byId('adopt-button').hidden = mutating || !mutable || report;
  byId('reject-button').hidden = mutating || !mutable || wiState.currentEntry.kind !== 'awi';
  byId('hold-button').hidden = mutating || !(processable || terminal);
  byId('unhold-button').hidden = mutating || !held;
  const prioritySetting = byId('priority-setting');
  prioritySetting.hidden = mutating || wiState.currentEntry?.kind !== 'awi' ||
    !['inbox', 'hold'].includes(wiState.currentEntry.state);
  // 自動の読み直しで選びかけの値を戻さないよう、開き直した時と保存値が変わった時だけ選び直す。 pyfltr: allow-comment
  const savedPriority = wiState.currentEntry?.priority || 'normal';
  if (!detailRead.isCurrent(shownPriority.visit) || shownPriority.value !== savedPriority) byId('priority-select').value = savedPriority;
  shownPriority = {visit: detailRead.visit, value: savedPriority};
  syncPriorityButton();
  // 処理中の項目も、続けないと決めたユーザーが詳細から直接inboxへ戻せるようにする（所有はサーバーの保存で外れる）。 pyfltr: allow-comment
  byId('return-to-inbox-button').hidden = mutating || !(terminal || wiState.currentEntry?.state === 'processing');
  byId('delete-button').hidden = mutating || !deletable;
  byId('save-entry-button').hidden = !editing;
  byId('save-user-comment-button').hidden = !commenting;
  byId('cancel-decision-button').hidden = !decisionAction;
  byId('confirm-adopt-button').hidden = decisionAction !== 'adopt';
  byId('confirm-reject-button').hidden = decisionAction !== 'reject';
  const more = byId('detail-more');
  if (more.dataset.answering !== String(answering)) {
    more.open = !answering && !matchMedia('(width <= 700px)').matches;
  }
  more.dataset.answering = String(answering);
  const extra = more.querySelector('.detail-more-actions');
  const edit = byId('edit-button');
  const adopt = byId('adopt-button');
  const editLocation = answering ? extra : document.querySelector('.detail-footer-right');
  const adoptLocation = answering ? extra : document.querySelector('.detail-footer-left');
  if (edit.parentElement !== editLocation) editLocation.prepend(edit);
  if (adopt.parentElement !== adoptLocation) adoptLocation.prepend(adopt);
  more.hidden = waiting || !Array.from(more.querySelectorAll('button')).some(button => !button.hidden);
  syncDetailMutationAvailability();
  edit.className = answering ? 'button-secondary' : 'button-primary';
  if (!editing) setFieldError(byId('edit-content'), byId('edit-content-error'), '');
  if (!answering) setFieldError(byId('answer-input'), byId('answer-input-error'), '');
  if (!commenting) setFieldError(byId('user-comment-input'), byId('user-comment-input-error'), '');
}

// 変える値を選んだ時だけ、保存する操作を出す。 pyfltr: allow-comment
export function syncPriorityButton() {
  byId('priority-button').hidden = byId('priority-setting').hidden ||
    byId('priority-select').value === (wiState.currentEntry?.priority || 'normal');
}

// 返事のない報告は開いている間、返事は閉じた後も、ユーザーの確認を受け付ける。 pyfltr: allow-comment
export function confirmableEntry(entry) {
  return entry?.unconfirmed_reply === true || entry?.report === true && MUTABLE_STATES.has(entry.state);
}

export function answerableEntry(entry) {
  if (entry?.kind !== 'uwi') return false;
  return MUTABLE_STATES.has(entry.state) || (entry.thread === true && TERMINAL_STATES.has(entry.state)) ||
    wiState.displayMode === 'waiting';
}

// 会話では、最新の問いに答える前と、その問いへの回答を書き換えている間だけ選択肢を出す。 pyfltr: allow-comment
function choicesInUse(entry) {
  if (entry.thread !== true) return true;
  if (TERMINAL_STATES.has(entry.state)) return false;
  if (entry.awaiting_answer === true) return true;
  return wiState.editingPostId !== '' && entry.posts.findLast(post => post.kind !== 'answer')?.kind === 'question';
}

function renderAnswerChoices(entry) {
  const container = byId('answer-choices');
  const choices = !choicesInUse(entry) ? [] : entry.question_type === 'yes-no' ? ['はい', 'いいえ'] :
    ['choice', 'post-approval'].includes(entry.question_type) && Array.isArray(entry.choices) ? entry.choices : [];
  // 会話形式の報告と返事は、「確認した」を事後承認の選択肢と同じ行に同じ見た目で置く。 pyfltr: allow-comment
  // 以前の形式の報告は下の操作の行へ戻す。 pyfltr: allow-comment
  const confirmButton = byId('confirm-report-button');
  const confirmsThread = entry.thread === true && (entry.report === true || entry.unconfirmed_reply === true);
  if (!confirmsThread) byId('answer-attachment-button').before(confirmButton);
  container.replaceChildren(...choices.map(value => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'button-secondary';
    button.textContent = value;
    button.addEventListener('click', () => {
      byId('answer-input').value = value;
      byId('answer-input').dispatchEvent(new Event('input', {bubbles: true}));
      byId('answer-input').focus();
    });
    return button;
  }), ...(confirmsThread ? [confirmButton] : []));
}

// 語は「何に答えているか」で決める。直近のエージェントの投稿が問い（またはユーザー自身の質問）なら、 pyfltr: allow-comment
// その問いへの投稿（編集中を含む）は「回答」。報告・返事・閉じる一言の後と、閉じた後の投稿は「返信」。 pyfltr: allow-comment
export function answerWord(entry) {
  if (entry?.thread !== true) return '回答';
  if (TERMINAL_STATES.has(entry.state)) return '返信';
  const posts = Array.isArray(entry.posts) ? entry.posts : [];
  const lastAgent = posts.findLast(post => post.author === 'agent');
  return !lastAgent || lastAgent.kind === 'question' ? '回答' : '返信';
}
