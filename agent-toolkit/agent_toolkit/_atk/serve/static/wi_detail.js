import {formatCliTime, identifierElement, readFailure} from "./common.js";
// WI詳細の表示・選択と外部更新時の入力保護。
import {
  DELETABLE_STATES, EDITABLE_STATES, FRONTMATTER_EXCLUDED_KEYS, MUTABLE_STATES, PROCESSABLE_STATES,
  TERMINAL_STATES, byId, deleteEntrySnapshot, entryKey, ownerText, repositoryName, wiState
} from "./wi_state.js";
import {
  entrySelectionFromUrl, entryStateText, refreshCooldownDisplays, stateLabel
} from "./wi_list_render.js";
import {
  renderWaitingNavigation
} from "./wi_waiting.js";
import {
  api, clearDetailInputFailure, clearDialogMessages, closeDialog, deliverOperationMessage, detailFailureMessage,
  openDetailDialog, setFieldError, setGlobalError,
  setTextMessage
} from "./wi_feedback.js";
import {
  reloadFromExternalChange
} from "./wi.js";
import {
  loadEntries, renderListLoading
} from "./wi_list.js";
import {
  REFERENCE, attachmentUrl, createAttachmentInput
} from "./wi_attachments.js";
import {
  BASE_PATH, markUnedited, setUpdateError, setDisplayedReadError
} from "./common.js";

import {resetCopyButton} from "./copy_button.js";
import {closeWiReferences, configureWiReferences, entryPageUrl, linkWiReferences, wiLink} from "./wi_reference.js";

configureWiReferences(renderDetailView, entry => {
  closeDetailDialog();
  if (!byId("detail-dialog").open) void selectEntry(entry);
}, filename => api(`/api/entries/${encodeURIComponent(filename)}`));

// 末尾からこの距離までは、末尾を見ているとみなして届いた投稿まで進む。 pyfltr: allow-comment
const FOLLOW_END_PX = 48;

export const editAttachments = createAttachmentInput({
  prefix: 'edit', dropZone: byId('detail-dialog'), refusal: () => byId('edit-panel').hidden ? null : ''
});

export const answerAttachments = createAttachmentInput({
  prefix: 'answer', contentId: 'answer-input', dropZone: byId('detail-dialog'),
  refusal: () => byId('answer-panel').hidden || wiState.currentEntry?.thread !== true ? null : '',
  owned: editingPostAttachments
});

// 書き換え中の投稿だけが参照する添付の名前を返す。エージェントやほかの投稿の添付は含めない。 pyfltr: allow-comment
function editingPostAttachments(entry) {
  if (!wiState.editingPostId) return new Set();
  const names = posts => posts.flatMap(post =>
    [...`${post.body ?? ''}\n${post.verification ?? ''}`.matchAll(REFERENCE)].map(match => match[1]));
  const others = new Set(names(entry.posts.filter(post => post.id !== wiState.editingPostId)));
  return new Set(names(entry.posts.filter(post => post.id === wiState.editingPostId)).filter(name => !others.has(name)));
}

function updateCurrentRowSelection() {
  document.querySelectorAll('.entry-select').forEach(button => {
    button.setAttribute('aria-current', String(button.dataset.key === entryKey(wiState.currentEntry)));
  });
}

function markDetailPending(key, delta) {
  const count = (wiState.detailPendingKeys.get(key) || 0) + delta;
  if (count > 0) wiState.detailPendingKeys.set(key, count);
  else wiState.detailPendingKeys.delete(key);
  const row = entryButtonForKey(key)?.closest('.entry-row');
  if (count > 0) row?.setAttribute('aria-busy', 'true');
  else row?.removeAttribute('aria-busy');
}

export function entryButtonForKey(key) {
  return Array.from(document.querySelectorAll('.entry-select')).find(button => button.dataset.key === key) || null;
}

function detailReturnTarget() {
  const currentOrigin = entryButtonForKey(wiState.detailOriginKey);
  if (currentOrigin) return currentOrigin;
  const original = wiState.dialogOrigins.get('detail-dialog');
  if (original?.isConnected) return original;
  const firstRow = document.querySelectorAll('.entry-select')[0];
  if (firstRow) return firstRow;
  const emptyAction = [
    byId('empty-clear-button'), byId('empty-all-states-button'), byId('empty-all-periods-button'), byId('empty-create-button')
  ]
    .find(button => !button.hidden);
  return emptyAction || byId('search-input');
}

function formatMetadataValue(value) {
  if (value !== null && typeof value === 'object') return JSON.stringify(value, null, 2);
  return value === null ? 'null' : String(value);
}

function formatMetadataKey(key) {
  if (key && typeof key === 'object' && !Array.isArray(key) &&
      typeof key.type === 'string' && Object.prototype.hasOwnProperty.call(key, 'value')) {
    if (key.type === 'str') return String(key.value);
    return `${key.type}: ${formatMetadataValue(key.value)}`;
  }
  return String(key);
}

function metadataEntries(entry) {
  const result = entry.frontmatter_entries.map(item => ({key: item.key, value: item.value}));
  for (const key of ['target_repo', 'target_branch', 'source']) {
    if (!result.some(item => item.key?.type === 'str' && item.key.value === key) &&
        entry[key] !== undefined && entry[key] !== null) {
      result.push({key: {type: 'str', value: key}, value: entry[key]});
    }
  }
  return result;
}

function appendMetadataItem(metadata, label, value, entry) {
  if (value === undefined) return;
  const item = document.createElement('div');
  item.className = 'metadata-item';
  const term = document.createElement('dt');
  term.textContent = label;
  const definition = document.createElement('dd');
  if (label === 'depends_on' && Array.isArray(value)) {
    if (!value.length) definition.textContent = 'なし';
    for (const filename of value) {
      const line = document.createElement('div');
      if (typeof filename === 'string' && filename !== entry.filename) line.append(wiLink(filename));
      else line.textContent = formatMetadataValue(filename);
      definition.append(line);
    }
  } else if (label === 'target_repo' && typeof value === 'string') {
    definition.textContent = repositoryName(entry?.target_repo_id || value, value);
    definition.title = value;
  } else {
    // pyfltr: allow-comment 空白を含まない英数字だけの値（日時・ホスト名・キーなど）は識別子として途中で折らない。
    const text = formatMetadataValue(value);
    if (/^[\x21-\x7e]+$/.test(text)) definition.append(identifierElement(text));
    else definition.textContent = text;
    if (entry && label !== 'depends_on') linkWiReferences(definition, entry);
  }
  item.append(term, definition);
  metadata.append(item);
}

// pyfltr: allow-comment キーと値の欄は`atk wi show`が出すfrontmatterと同じ値（日時は保存された形）で示す。
function renderMetadata(entry, metadata) {
  metadata.replaceChildren();
  if (entry.answered === true || entry.answered === false) {
    appendMetadataItem(metadata, 'answered', entry.answered);
  }
  if (entry.owner) appendMetadataItem(metadata, 'owner', ownerText(entry.owner));
  const items = metadataEntries(entry);
  for (const item of items) {
    const key = item.key;
    if (key?.type === 'str' && (key.value === 'state' || FRONTMATTER_EXCLUDED_KEYS.has(key.value))) continue;
    if (entry.source === 'process-loop' && key?.type === 'str' &&
        ['proposal_id', 'proposal_fingerprint'].includes(key.value)) continue;
    appendMetadataItem(metadata, formatMetadataKey(key), item.value, entry);
  }
  if (entry.updated_at && !items.some(({key}) => key?.type === 'str' && key.value === 'updated_at')) {
    appendMetadataItem(metadata, 'updated_at', formatCliTime(entry.updated_at));
  }
}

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

function previousAnswer(entry) {
  if (entry?.thread !== true || entry.posts?.at(-1)?.author !== 'agent') return null;
  return entry.posts.findLast(post => post.author === 'user' && post.kind === 'answer') ?? null;
}

function showPreviousAnswerControl(content, entry) {
  const previous = previousAnswer(entry);
  if (!previous) return;
  const posts = Array.from(content.querySelectorAll('.uwi-thread > .uwi-post'));
  const target = posts.find(post => post.dataset.postId === previous.id);
  const header = posts.at(-1)?.querySelector('.uwi-post-header');
  if (!header || !target) return;
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'button-secondary';
  button.textContent = '前の自分の回答を読む';
  button.addEventListener('click', () => {
    target.tabIndex = -1;
    target.focus({preventScroll: true});
    target.scrollIntoView({block: 'start'});
  });
  header.append(button);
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

function renderDetailView(entry, part) {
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
  showPreviousAnswerControl(content, entry);
  if (part === byId) showAnswerEditControl(content, entry);
  renderMetadata(entry, part('detail-metadata'));
}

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
  // 回答できるUWIは閲覧中から回答欄を表示し、回答と他の操作を切り替えなしで行えるようにする。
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
  const posted = previousAnswer(wiState.currentEntry) !== null || wiState.currentEntry?.answer_editable === true;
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
  // 連続回答では本文の読取領域を確保する。編集・状態操作は詳細を閉じて通常/検索表示から行える。
  document.querySelector('.detail-footer-left').hidden = waiting;
  document.querySelector('.detail-footer-right').hidden = waiting;
  byId('user-comment-panel').hidden = !commenting;
  // 採否のメモは採用・却下の操作モードでだけ表示し、閲覧中の本文とユーザーコメントの欄から分ける。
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
  const prioritySource = `${wiState.detailSessionGeneration}:${savedPriority}`;
  const prioritySelect = byId('priority-select');
  if (prioritySelect.dataset.source !== prioritySource) prioritySelect.value = savedPriority;
  prioritySelect.dataset.source = prioritySource;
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

export function syncDetailMutationAvailability() {
  for (const id of [
    'edit-button', 'user-comment-button', 'delete-button',
    'save-entry-button', 'save-answer-button', 'save-user-comment-button',
    'confirm-report-button',
    'adopt-button', 'reject-button', 'hold-button', 'unhold-button', 'return-to-inbox-button', 'priority-button',
    'confirm-adopt-button', 'confirm-reject-button'
  ]) {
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
      syncDetailMutationAvailability();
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

// 2件以上のやりとりは、開いた直後に最新のエージェントの投稿へフォーカスを置いて表示する。 pyfltr: allow-comment
// 最新のエージェントの投稿が1件目なら、表題（問い）を表示域に収める位置から表示する。 pyfltr: allow-comment
export function focusLatestPost() {
  const post = byId('uwi-latest-post');
  const body = byId('detail-dialog-body');
  if (!post || !body) return false;
  const first = post === post.parentElement?.firstElementChild;
  const title = first ? post.closest('.uwi-thread')?.previousElementSibling : null;
  const target = title?.matches('h1') ? title : post;
  body.scrollTop += target.getBoundingClientRect().top - body.getBoundingClientRect().top;
  post.focus({preventScroll: true});
  return true;
}

// 画面で見えている変化を、支援技術にだけ伝える。 pyfltr: allow-comment
export function announceDetail(message) {
  byId('detail-announcement').textContent = message;
}

// やりとりの末尾を見せる。画像は読み込みの後に高さが決まるため、その時にもう一度合わせる。 pyfltr: allow-comment
function showThreadEnd() {
  const body = byId('detail-dialog-body');
  const toEnd = () => { body.scrollTop = body.scrollHeight; };
  toEnd();
  for (const image of byId('detail-content').querySelectorAll('.uwi-post:last-child img')) {
    if (!image.complete) image.addEventListener('load', toEnd, {once: true});
  }
}

// 送った投稿か、書き換えた結果を、開いたままのやりとりに表示する。 pyfltr: allow-comment
export function displaySentAnswer(entry, message) {
  wiState.editingPostId = '';
  resetAnswerInput();
  displayEntry(entry);
  showThreadEnd();
  announceDetail(message);
  byId('answer-input').focus();
}

// 最新のエージェントの投稿を、上端に重なる通知を避けて見せる。 pyfltr: allow-comment
function revealLatestPost() {
  const post = byId('uwi-latest-post');
  if (!post) return;
  post.scrollIntoView({block: 'start', behavior: 'instant'});
  const covered = Math.max(...['detail-alert', 'detail-status'].map(id => byId(id))
    .map(notice => notice.hidden ? 0 : notice.getBoundingClientRect().bottom));
  byId('detail-dialog-body').scrollTop -= Math.max(0, covered - post.getBoundingClientRect().top);
}

// 外部の更新を、書きかけを残して表示する。`unsent`は、送る直前の更新で送信を止めた時。 pyfltr: allow-comment
export function displayArrivedEntry(entry, {unsent = false} = {}) {
  const body = byId('detail-dialog-body');
  const known = new Set((wiState.currentEntry.posts ?? []).map(post => post.id));
  const arrived = (entry.posts ?? []).some(post => post.author === 'agent' && !known.has(post.id));
  const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight <= FOLLOW_END_PX;
  const editing = wiState.editingPostId !== '';
  const scrollTop = body.scrollTop;
  displayEntry(entry);
  body.scrollTop = scrollTop;
  const drafting = answerInputChanged();
  if (editing && !wiState.editingPostId) {
    deliverOperationMessage('編集していた自分の投稿は、外部で更新されたため、直すことも取り消すこともできません。' +
      (drafting ? '書いた文は新しい投稿として送れます。' : '続きは新しい投稿で書いてください。'), unsent);
  } else if (unsent) {
    deliverOperationMessage('新しい投稿が届いたため、まだ送っていません。読んでから、もう一度送信してください。', true);
  } else if (arrived && drafting) deliverOperationMessage('エージェントの新しい投稿が届きました。');
  else if (arrived) announceDetail('エージェントの新しい投稿が届きました。');
  if (unsent || arrived && atEnd) revealLatestPost();
}

export function displayEntry(entry) {
  // 同じ項目の再表示（外部変更の反映など）では、入力途中の回答を保持する。
  const sameEntry = entryKey(wiState.currentEntry) === entryKey(entry);
  const changed = sameEntry && answerInputChanged();
  const saved = changed && answerSavedIn(entry);
  const keepTypedAnswer = changed && !saved;
  // 書き換え中の投稿が最後でなくなれば、残した入力は新しい投稿になる。 pyfltr: allow-comment
  if (!sameEntry || saved || entry.answer_editable !== true || entry.posts?.at(-1)?.id !== wiState.editingPostId) {
    wiState.editingPostId = '';
  }
  wiState.currentEntry = entry;
  if (!sameEntry) {
    // 前の項目の知らせを、移った先の項目のものと誤認させない。 pyfltr: allow-comment
    announceDetail('');
    setTextMessage('detail-status', '');
  }
  if (!byId('detail-view')) {
    const template = byId('detail-view-template');
    template.after(template.content.cloneNode(true));
  }
  if (keepTypedAnswer) {
    byId('answer-input').dataset.initialValue = openingAnswer(entry);
    answerAttachments.refresh(entry);
  } else resetAnswerInput();
  wiState.detailRefreshRequired = false;
  byId('decision-note').value = '';
  // 送れなかった理由は、書きかけとともに残す。 pyfltr: allow-comment
  if (!keepTypedAnswer) setTextMessage('detail-alert', '');
  renderDetailView(entry, byId);
  refreshCooldownDisplays();
  setDetailMode('view');
  updateCurrentRowSelection();
  if (entrySelectionFromUrl()) history.replaceState({atkEntry: true}, '', entryPageUrl(entry));
}

// 一覧の行と開いている詳細の対象は、外部操作で移動・削除され得る。移動はサーバーが全状態から最新の状態を
// 探して返すため、詳細APIの404は削除済みを意味する。エンドユーザーへ再操作を求めず、削除済みの通知と一覧の更新を行う。
function reportDeletedEntry(filename, {reloadList = true} = {}) {
  deliverOperationMessage(`${filename}は削除されたため表示できません。`);
  if (reloadList) void reloadFromExternalChange();
}

export async function selectEntry(entry, origin = null, {ignoreNotFound = false, recovering = false} = {}) {
  if (!recovering) setUpdateError('wi', 'detail');
  const requestGeneration = ++wiState.detailRequestGeneration;
  const sessionGeneration = ++wiState.detailSessionGeneration;
  const requestIsCurrent = () => requestGeneration === wiState.detailRequestGeneration &&
    sessionGeneration === wiState.detailSessionGeneration;
  wiState.detailOrigin = origin || document.activeElement;
  wiState.detailOriginKey = entryKey(entry);
  clearDialogMessages('detail');
  wiState.detailRequestPending = true;
  renderListLoading();
  const pendingKey = origin?.closest('.entry-row') ? entryKey(entry) : '';
  if (pendingKey) markDetailPending(pendingKey, 1);
  try {
    const payload = await api(`/api/entries/${encodeURIComponent(entry.filename)}`);
    if (!requestIsCurrent()) return;
    setUpdateError('wi', 'detail');
    displayEntry(payload.entry);
    openDetailDialog(wiState.detailOrigin);
    focusLatestPost();
    if (payload.entry.state !== entry.state) void loadEntries({showLoading: false});
  } catch (error) {
    if (!requestIsCurrent()) return;
    if (error.status === 404) {
      setUpdateError('wi', 'detail');
      if (!ignoreNotFound) reportDeletedEntry(entry.filename);
      return;
    }
    if (readFailure(error.status) !== "temporary") {
      setUpdateError('wi', 'detail');
      setGlobalError(error.message);
    }
    else setDisplayedReadError('wi', 'detail', 'WIの詳細を取得できません。', () => selectEntry(entry, origin, {ignoreNotFound, recovering: true}));
  } finally {
    if (pendingKey) markDetailPending(pendingKey, -1);
    if (requestIsCurrent()) {
      wiState.detailRequestPending = false;
      renderListLoading();
    }
  }
}

export function closeDeleteDialog({restoreFocus = true} = {}) {
  closeDialog(byId('delete-dialog'), {restoreFocus});
  wiState.deleteDialogEntrySnapshot = '';
}

export function invalidateDeleteConfirmation() {
  if (!byId('delete-dialog').open) return false;
  closeDeleteDialog({restoreFocus: false});
  byId('detail-dialog-body').focus();
  return true;
}

const DELETE_RECONFIRM_MESSAGE =
  '外部更新により削除確認を閉じました。詳細を確認し、削除操作をやり直してください。';
export const DETAIL_CONFLICT_RECOVERY =
  '未保存の入力があれば、閉じる前にコピーして退避してください。' +
  '詳細を開き直し、最新の内容へ必要な変更だけを反映して保存してください。';

export const EDIT_CONFLICT_RECOVERY =
  '本文の入力はコピーして退避してください。' +
  '「最新の内容を読み込む」で本文を最新へ置き換え、必要な変更だけを反映して保存してください。添付の変更は残ります。';

export const DELETE_CONFLICT_MESSAGE =
  '外部更新により削除確認を閉じました。詳細を閉じて開き直してから削除してください。';

function reportExternalDetailFailure(error, deleteConfirmationInvalidated) {
  const invalidated = invalidateDeleteConfirmation() || deleteConfirmationInvalidated;
  const recovery = invalidated ? ` ${DELETE_RECONFIRM_MESSAGE}` : '';
  setTextMessage('detail-alert', detailFailureMessage(error, '', recovery));
}

function detailInputChanged() {
  const mode = currentDetailMode();
  return mode === 'edit' && editInputChanged() ||
    answerInputChanged() ||
    mode === 'user-comment' && byId('user-comment-input').value !== (wiState.currentEntry?.user_comment || '') ||
    mode.startsWith('decide-') && byId('decision-note').value !== '';
}

// 通知の対象を開く前に、入力も送信中の操作も無い閲覧だけの詳細を閉じる。閉じない詳細は残り、画面は新しいウィンドウでの表示へ回す。 pyfltr: allow-comment
export function closeIdleDetailForNotification() {
  if (!byId('detail-dialog').open || document.querySelectorAll('dialog[open]').length !== 1) return;
  if (wiState.detailMutationPending || wiState.waitingMovePending || detailInputChanged()) return;
  closeDetailDialog({updateUrl: false, force: true});
}

export function closeDetailDialog({updateUrl = true, force = false} = {}) {
  const detailDialog = byId('detail-dialog');
  const deleteDialog = byId('delete-dialog');
  const hadOpenDialog = detailDialog.open || deleteDialog.open;
  if (!hadOpenDialog && !wiState.currentEntry) return;
  if (!force && detailInputChanged() && !window.confirm('変更した入力を破棄しますか？')) return;
  setUpdateError('wi', 'detail');
  closeWiReferences();
  const returnTarget = detailReturnTarget();
  wiState.detailRequestGeneration += 1;
  wiState.detailSessionGeneration += 1;
  wiState.detailRequestPending = false;
  renderListLoading();
  closeDeleteDialog({restoreFocus: false});
  closeDialog(detailDialog, {restoreFocus: false});
  wiState.currentEntry = null;
  wiState.editingPostId = '';
  answerAttachments.reset();
  wiState.unconfirmedDetailSave = null;
  wiState.detailOriginKey = '';
  wiState.detailRefreshRequired = false;
  setTextMessage('detail-alert', '');
  setDetailMode('view');
  updateCurrentRowSelection();
  if (updateUrl && globalThis.location?.pathname === `${BASE_PATH}/` && entrySelectionFromUrl()) {
    history.replaceState({atkEntry: false}, '', `${BASE_PATH}/`);
  }
  if (hadOpenDialog && returnTarget && typeof returnTarget.focus === 'function') returnTarget.focus();
}

export async function restoreEntryFromUrl() {
  const selection = entrySelectionFromUrl();
  if (!selection) {
    if (byId('detail-dialog').open || wiState.currentEntry) closeDetailDialog({updateUrl: false});
    return;
  }
  const origin = document.querySelector(`.entry-select[data-key="${CSS.escape(entryKey(selection))}"]`);
  await selectEntry(selection, origin, {ignoreNotFound: true});
}

function currentDetailMode() {
  if (!byId('edit-panel').hidden) return 'edit';
  if (!byId('user-comment-panel').hidden) return 'user-comment';
  if (!byId('decision-panel').hidden) return `decide-${byId('decision-panel').dataset.action}`;
  return 'view';
}

export function refreshUserCommentMode(entry, message) {
  const input = byId('user-comment-input');
  const value = input.value;
  wiState.detailOriginKey = entryKey(entry);
  displayEntry(entry);
  input.value = value;
  setDetailMode('user-comment');
  setTextMessage('detail-alert', message, {inputMode: 'user-comment'});
  input.focus();
}

// 詳細ダイアログから変更操作を送信している間は、開いている詳細の再読込を保留し、保留したことだけを記録する。
// その間に届く更新通知には操作自身の書込みが含まれ、外部更新として比べると成功した操作に警告を表示する。
// 操作によっては項目の状態も変わり、詳細の表示が書き換わる。保留した再読込は失敗時にだけ実行する。
function deferDetailReloadWhileMutating() {
  if (!wiState.detailMutationPending) return false;
  wiState.detailReloadDeferred = true;
  return true;
}

export async function reloadOpenDetailFromExternalChange({timing = {}} = {}) {
  if (!byId('detail-dialog').open || !wiState.currentEntry) return;
  if (wiState.detailOriginKey !== entryKey(wiState.currentEntry)) return;
  if (deferDetailReloadWhileMutating()) return;
  const sessionGeneration = wiState.detailSessionGeneration;
  const filename = wiState.currentEntry.filename;
  const requestGeneration = ++wiState.detailRequestGeneration;
  // 送信の開始前に始まった再読込も、応答を待つ間に結果を反映せず保留へ回す。
  const requestIsCurrent = () => !deferDetailReloadWhileMutating() &&
    requestGeneration === wiState.detailRequestGeneration &&
    sessionGeneration === wiState.detailSessionGeneration && byId('detail-dialog').open &&
    wiState.currentEntry?.filename === filename;
  let deleteConfirmationInvalidated = false;
  if (byId('delete-dialog').open && deleteEntrySnapshot(wiState.currentEntry) !== wiState.deleteDialogEntrySnapshot) {
    deleteConfirmationInvalidated = invalidateDeleteConfirmation();
  }
  let resolvedEntry = null;
  try {
    const payload = await api(`/api/entries/${encodeURIComponent(filename)}`, {timing});
    if (!requestIsCurrent()) return;
    resolvedEntry = payload.entry;
    setUpdateError('wi', 'detail');
  } catch (error) {
    if (!requestIsCurrent()) return;
    if (error.status !== 404) {
      if (readFailure(error.status) !== "temporary") {
        setUpdateError('wi', 'detail');
        reportExternalDetailFailure(error, deleteConfirmationInvalidated);
      } else {
        const invalidated = invalidateDeleteConfirmation() || deleteConfirmationInvalidated;
        if (invalidated && byId('detail-alert').hidden) setTextMessage('detail-alert', DELETE_RECONFIRM_MESSAGE);
        setDisplayedReadError('wi', 'detail', 'WIの詳細を取得できません。', reloadOpenDetailFromExternalChange);
      }
      return;
    }
    setUpdateError('wi', 'detail');
    deleteConfirmationInvalidated = invalidateDeleteConfirmation() || deleteConfirmationInvalidated;
  }
  if (!resolvedEntry) {
    if (wiState.displayMode === 'waiting') {
      wiState.detailRefreshRequired = true;
      syncDetailMutationAvailability();
      setTextMessage('detail-alert', '項目が削除されました。入力は残っています。必要なら控えてから、閉じるかほかの項目へ移ってください。');
      return;
    }
    closeDetailDialog({force: true});
    reportDeletedEntry(filename, {reloadList: false});
    return;
  }
  const detailChanged = resolvedEntry.state !== wiState.currentEntry.state ||
    resolvedEntry.content !== wiState.currentEntry.content;
  if (byId('delete-dialog').open && deleteEntrySnapshot(resolvedEntry) !== wiState.deleteDialogEntrySnapshot) {
    deleteConfirmationInvalidated = invalidateDeleteConfirmation() || deleteConfirmationInvalidated;
  }
  const unconfirmed = wiState.unconfirmedDetailSave;
  if (unconfirmed?.sessionGeneration === sessionGeneration && unconfirmed.filename === filename) {
    if (unconfirmed.matchesSaved(resolvedEntry)) {
      wiState.unconfirmedDetailSave = null;
      wiState.detailOriginKey = entryKey(resolvedEntry);
      displayEntry(resolvedEntry);
      const message = `${filename}の入力は保存済みです。`;
      if (unconfirmed.onSuccess) await unconfirmed.onSuccess(message);
      else setTextMessage('detail-status', message);
      return true;
    }
    if (detailChanged) wiState.unconfirmedDetailSave = null;
  }
  const mode = currentDetailMode();
  if (mode === 'user-comment' && detailChanged) {
    const message = resolvedEntry.user_comment_editable === true
      ? '外部で項目が更新されました。入力を保持して最新内容を再取得しました。'
      : `${stateLabel(resolvedEntry.state)}へ移動したためユーザーコメントを保存できません。入力は保持しています。`;
    refreshUserCommentMode(resolvedEntry, message);
    updateCurrentRowSelection();
    return;
  }
  // 編集・採否のモードと、閲覧中に入力途中の回答がある場合は、入力を保持して保存を止める。
  // 入力が最新内容の回答と同じなら保存済みである（commitだけ失敗した保存の再表示など）ため、保護せずに表示を更新する。
  // 会話の回答欄では、書きかけを残したまま最新のやりとりを表示し、続けて送れるようにする。 pyfltr: allow-comment
  if (mode === 'view' && resolvedEntry.thread === true && answerableEntry(resolvedEntry)) {
    wiState.detailOriginKey = entryKey(resolvedEntry);
    // ほかの項目の更新では描き直さず、開いた選択肢や読む位置を保つ。 pyfltr: allow-comment
    if (detailChanged || wiState.detailRefreshRequired) displayArrivedEntry(resolvedEntry);
    restoreDetailNotices(resolvedEntry, deleteConfirmationInvalidated);
    return;
  }
  const unsavedAnswer = answerInputChanged() && !answerSavedIn(resolvedEntry);
  if (mode !== 'view' || unsavedAnswer) {
    wiState.currentEntry = {...wiState.currentEntry, state: resolvedEntry.state};
    wiState.detailOriginKey = entryKey(wiState.currentEntry);
    if (detailChanged) {
      // 回復操作を求めた後の通知は、保存失敗などの具体的な理由を一般警告で上書きしない。
      if (!wiState.detailRefreshRequired) {
        setTextMessage(
          'detail-alert',
          '外部で項目が更新されました。' + (mode === 'edit' ? EDIT_CONFLICT_RECOVERY : DETAIL_CONFLICT_RECOVERY)
        );
      }
      wiState.detailRefreshRequired = true;
      setDetailMode(mode);
    }
    updateCurrentRowSelection();
    return;
  }
  wiState.detailOriginKey = entryKey(resolvedEntry);
  displayEntry(resolvedEntry);
  restoreDetailNotices(resolvedEntry, deleteConfirmationInvalidated);
}

function restoreDetailNotices(entry, deleteConfirmationInvalidated) {
  if (deleteConfirmationInvalidated) setTextMessage('detail-alert', DELETE_RECONFIRM_MESSAGE);
  else if (wiState.syncIncompleteNotice?.sessionGeneration === wiState.detailSessionGeneration &&
    wiState.syncIncompleteNotice.filename === entry.filename) {
    setTextMessage('detail-alert', wiState.syncIncompleteNotice.message);
  }
}

export function enterEdit() {
  if (!wiState.currentEntry) return;
  byId('edit-content').value = wiState.currentEntry.content;
  editAttachments.reset(wiState.currentEntry);
  setDetailMode('edit');
  byId('edit-content').focus();
}

// 添付だけが外部で変わって保存を拒否された編集へ、最新の添付を取り込む。 pyfltr: allow-comment
export function refreshEditAttachments(entry) {
  if (!editAttachments.refresh(entry)) return false;
  wiState.currentEntry = {...wiState.currentEntry, attachments: entry.attachments};
  renderDetailView(wiState.currentEntry, byId);
  return true;
}

function editInputChanged() {
  return byId('edit-content').value !== wiState.currentEntry?.content || editAttachments.changed();
}

// 外部の更新で保存を止めた編集を、添付の変更を持ったまま最新の内容から続ける。 pyfltr: allow-comment
export async function reloadEditFromLatest() {
  const entry = wiState.currentEntry;
  if (!entry || byId('edit-panel').hidden) return;
  if (byId('edit-content').value !== entry.content && !window.confirm('入力した本文を最新の内容に置き換えますか？')) return;
  const sessionGeneration = wiState.detailSessionGeneration;
  const current = () => sessionGeneration === wiState.detailSessionGeneration && !byId('edit-panel').hidden;
  let latest;
  try {
    latest = (await api(`/api/entries/${encodeURIComponent(entry.filename)}`)).entry;
  } catch (error) {
    if (current()) setTextMessage('detail-alert', detailFailureMessage(error, '最新の内容を読み込めませんでした。 '));
    return;
  }
  if (!current()) return;
  wiState.currentEntry = latest;
  wiState.detailOriginKey = entryKey(latest);
  wiState.detailRefreshRequired = false;
  byId('edit-content').value = latest.content;
  editAttachments.load(latest);
  setTextMessage('detail-alert', '');
  renderDetailView(latest, byId);
  setDetailMode('edit');
  byId('edit-content').focus();
}

// 編集・コメント・採否のモードでは回答欄を隠すが、入力途中の回答は保持しているため、表示状態ではなく回答できる項目かで判定する。
export function answerInputChanged() {
  const answerable = answerableEntry(wiState.currentEntry);
  return answerable && (byId('answer-input').value !== openingAnswer(wiState.currentEntry) || answerAttachments.changed());
}

// 会話形式の回答欄は新しい投稿のために空で開き、書き換え中だけ直す投稿の文を入れる。 pyfltr: allow-comment
function openingAnswer(entry) {
  return entry.thread === true && !wiState.editingPostId ? '' : entry.answer || '';
}

function resetAnswerInput() {
  byId('answer-input').value = openingAnswer(wiState.currentEntry);
  markUnedited(byId('answer-input'));
  setFieldError(byId('answer-input'), byId('answer-input-error'), '');
  answerAttachments.reset(wiState.currentEntry);
}

// 入力が`entry`に保存済みかを返す。会話形式では、`base`になかった同じ文の自分の投稿があれば保存済みとみなす。 pyfltr: allow-comment
// 応答を失った保存の後に入力を残すと、同じ文を2回投稿させるため。 pyfltr: allow-comment
export function answerSavedIn(entry, base = wiState.currentEntry) {
  const answer = byId('answer-input').value.trim();
  if (entry.thread !== true) return (entry.answer || '') === answer;
  const posts = entry.posts ?? [];
  const editing = wiState.editingPostId;
  if (!answer) return editing !== '' && !posts.some(post => post.id === editing) && !answerAttachments.hasPending();
  const known = new Set((base.posts ?? []).map(post => post.id).filter(id => id !== editing));
  return posts.some(post => post.author === 'user' && post.kind === 'answer' && !known.has(post.id) &&
    post.body.trim() === answer) && answerAttachments.savedIn(entry);
}

function enterAnswerEdit() {
  const entry = wiState.currentEntry;
  if (!entry || entry.answer_editable !== true || wiState.detailRefreshRequired || wiState.detailMutationPending) return;
  if (answerInputChanged() && !window.confirm(`入力した${answerWord(entry)}を破棄しますか？`)) return;
  wiState.editingPostId = entry.posts.at(-1).id;
  resetAnswerInput();
  setDetailMode('view');
  byId('answer-input').focus();
}

function cancelAnswerEdit() {
  if (answerInputChanged() && !window.confirm('入力した変更を破棄しますか？')) return;
  wiState.editingPostId = '';
  resetAnswerInput();
  setDetailMode('view');
  byId('edit-answer-button')?.focus();
}

export function enterUserComment() {
  if (!wiState.currentEntry || wiState.currentEntry.user_comment_editable !== true) return;
  byId('user-comment-input').value = wiState.currentEntry.user_comment || '';
  setDetailMode('user-comment');
  byId('user-comment-input').focus();
}

export function enterDecision(action) {
  if (!wiState.currentEntry || wiState.detailRefreshRequired || !MUTABLE_STATES.has(wiState.currentEntry.state)) return;
  if (action === 'reject' && wiState.currentEntry.kind !== 'awi') return;
  byId('decision-note').value = '';
  setDetailMode(`decide-${action}`);
  byId('decision-note').focus();
}

// 編集や採否をやめて閲覧へ戻る。会話では、その間に届いた更新をここで表示し、書きかけを続けて送れるようにする。 pyfltr: allow-comment
function returnToView() {
  setDetailMode('view');
  if (!wiState.detailRefreshRequired || wiState.currentEntry.thread !== true) return;
  setTextMessage('detail-alert', '');
  void reloadOpenDetailFromExternalChange();
}

function cancelDetailEdit() {
  const entry = wiState.currentEntry;
  if (!entry) return;
  const editing = !byId('edit-panel').hidden;
  const unsaved = editing ? editInputChanged() :
    byId('user-comment-input').value !== (entry.user_comment || '');
  if (unsaved && !window.confirm('入力した変更を破棄しますか？')) return;
  clearDetailInputFailure(editing ? 'edit' : 'user-comment');
  if (editing && wiState.detailRefreshRequired) {
    setTextMessage('detail-alert', '外部で項目が更新されました。' + DETAIL_CONFLICT_RECOVERY);
  }
  returnToView();
  const origin = byId(editing ? 'edit-button' : 'user-comment-button');
  if (!editing) byId('detail-more').open = true;
  origin.focus();
}

byId('cancel-decision-button').addEventListener('click', () => {
  if (byId('decision-note').value !== '' && !window.confirm('入力した変更を破棄しますか？')) return;
  const action = byId('decision-panel').dataset.action;
  clearDetailInputFailure(`decide-${action}`);
  returnToView();
  if (action === 'reject') byId('detail-more').open = true;
  byId(`${action}-button`).focus();
});
byId('cancel-answer-edit-button').addEventListener('click', cancelAnswerEdit);
byId('cancel-detail-edit-button').addEventListener('click', cancelDetailEdit);
byId('cancel-detail-comment-button').addEventListener('click', cancelDetailEdit);
