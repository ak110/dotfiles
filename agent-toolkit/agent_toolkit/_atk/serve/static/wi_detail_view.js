import {mergeDocument, setText} from "./common.js";
import {resetCopyButton} from "./copy_button.js";
import {REFERENCE, attachmentUrl} from "./wi_attachments.js";
import {AWI_SETTINGS, changedSettings, reportWaitText, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {editAttachments, enterAnswerEdit} from "./wi_detail_inputs.js";
import {api, scrollAreaOf, setFieldError} from "./wi_feedback.js";
import {holdFocus} from "./focus_keeper.js";
import {renderDestinationOptions} from "./wi_list.js";
import {entryStateText} from "./wi_list_render.js";
import {renderMetadata} from "./wi_metadata.js";
import {linkWiReferences} from "./wi_reference.js";
import {
  DELETABLE_STATES, EDITABLE_STATES, MUTABLE_STATES, PROCESSABLE_STATES, SETTABLE_STATES, TERMINAL_STATES, byId, wiState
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
        link.target = '_blank';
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

export function rememberReadingPosition(trackParagraph = false) {
  const panel = scrollAreaOf(byId("detail-dialog-body"));
  const content = byId("detail-content");
  const top = panel.scrollTop;
  const offset = content.getBoundingClientRect().top - panel.getBoundingClientRect().top;
  const width = panel.clientWidth;
  const bounds = panel.getBoundingClientRect();
  const blocks = trackParagraph ? [...panel.querySelectorAll(".entry-content :is(p, li, h1, h2, h3, pre, tr)")] : [];
  const paragraph = blocks.findLast(node => {
    const rect = node.getBoundingClientRect();
    return rect.bottom > bounds.top && rect.top <= bounds.top + 16;
  }) ?? blocks.find(node => {
    const rect = node.getBoundingClientRect();
    return rect.height > 0 && rect.bottom > bounds.top && rect.top < bounds.bottom;
  });
  const previous = paragraph?.getBoundingClientRect();
  const fraction = previous ? Math.max(0, (bounds.top - previous.top) / previous.height) : 0;
  return () => {
    const current = scrollAreaOf(byId("detail-dialog-body"));
    if (paragraph?.isConnected && (current !== panel || width !== current.clientWidth)) {
      const rect = paragraph.getBoundingClientRect();
      const within = Math.max(0, fraction * rect.height - current.clientHeight / 8);
      current.scrollTop += rect.top - current.getBoundingClientRect().top + within;
    } else if (offset > 0) current.scrollTop = top;
    else current.scrollTop += content.getBoundingClientRect().top - current.getBoundingClientRect().top - offset;
  };
}

function requestHistory(entry) {
  const details = document.createElement("div");
  details.id = "request-history";
  details.hidden = true;
  const label = document.createElement("button");
  label.type = "button";
  label.id = "request-history-toggle";
  label.className = "button-secondary";
  label.setAttribute("aria-controls", details.id);
  label.setAttribute("aria-expanded", "false");
  byId("detail-scroll-actions").prepend(label);
  label.textContent = "元の依頼";
  const body = document.createElement("div");
  body.className = "ui-stack ui-divided";
  body.dataset.density = "loose";
  const stale = document.createElement("div");
  stale.className = "ui-notice";
  stale.dataset.tone = "error";
  stale.dataset.pinned = "end";
  stale.setAttribute("role", "alert");
  stale.hidden = true;
  const retry = document.createElement("button");
  retry.type = "button";
  retry.className = "button-secondary";
  retry.textContent = "再取得";
  retry.addEventListener("click", () => {
    if (!retry.hasAttribute("aria-disabled")) void load(true);
  });
  stale.append("元の依頼を更新できず、前の内容を表示しています。 ", retry);
  details.append(body, stale);
  let generation = 0;
  async function load(prompt = false) {
    const request = ++generation;
    if (prompt) {
      retry.setAttribute("aria-disabled", "true");
      retry.textContent = "取得中";
    }
    body.setAttribute("aria-busy", "true");
    if (!body.children.length) body.textContent = "元の依頼と続きの取得中";
    let restore;
    try {
      const {sections} = await api("/api/request-thread/" + encodeURIComponent(entry.filename), {prompt});
      if (request !== generation || !details.isConnected) return;
      if (!details.hidden) restore = rememberReadingPosition();
      if (document.activeElement === retry) byId("detail-dialog-body").focus({preventScroll: true});
      stale.hidden = true;
      label.hidden = !sections.length && details.hidden;
      if (!sections.length) {
        body.textContent = "この本文が最初の依頼です。続きはありません。";
        return;
      }
      if (!body.children.length) body.replaceChildren();
      mergeDocument(body, sections.map(({title, html, filename, attachments}) => {
        const item = document.createElement("section");
        item.className = "ui-stack";
        const heading = document.createElement("h2");
        heading.className = "section-heading";
        heading.textContent = title;
        const content = document.createElement("div");
        content.className = "entry-content markdown-body";
        content.dataset.density = "compact";
        content.innerHTML = html;
        content.querySelector("#uwi-latest-post")?.removeAttribute("id");
        renderAttachmentReferences(content, {filename, attachments});
        item.append(heading, content);
        linkWiReferences(item, entry);
        return item;
      }));
    } catch {
      if (request !== generation || !details.isConnected) return;
      if (body.children.length) {
        stale.hidden = false;
        return;
      }
      label.hidden = false;
      body.textContent = "元の依頼と続きを取得できません。閉じてもう一度開いてください。";
    } finally {
      if (request === generation) {
        body.removeAttribute("aria-busy");
        retry.removeAttribute("aria-disabled");
        retry.textContent = "再取得";
      }
      restore?.();
      if (entry.kind !== "uwi" && !byId("edit-panel").hidden) label.hidden = true;
    }
  }
  label.addEventListener("click", () => {
    details.hidden = !details.hidden;
    byId("detail-content").classList.toggle("ui-divided", !details.hidden);
    label.setAttribute("aria-expanded", String(!details.hidden));
    label.textContent = details.hidden ? "元の依頼" : "依頼を閉じる";
    if (!details.hidden) {
      if (!body.children.length && !body.hasAttribute("aria-busy")) void load(true);
      details.scrollIntoView({block: "start", behavior: "instant"});
    } else {
      generation++;
      body.removeAttribute("aria-busy");
      stale.hidden = true;
      body.replaceChildren();
      byId("detail-content").scrollIntoView({block: "start", behavior: "instant"});
    }
  });
  details.refresh = latest => {
    entry = latest;
    details.requestText = entry.content;
    if (label.getAttribute("aria-expanded") === "true") void load();
  };
  if (entry.kind === "uwi" && !entry.content.includes("origin_awi:")) {
    label.hidden = true;
    void load();
  }
  return details;
}

export function renderDetailView(entry, part) {
  const reopened = part('detail-filename').textContent !== entry.filename;
  if (part === byId && reopened) resetCopyButton(byId('detail-copy'));
  setText(part('detail-filename'), entry.filename);
  const status = part('detail-state');
  status.dataset.state = entry.state;
  status.textContent = entryStateText(entry);
  part('detail-view').hidden = false;
  if (part === byId) {
    const previous = document.getElementById("request-history");
    if (!reopened && previous && entry.kind === "awi") {
      if (previous.requestText !== entry.content) previous.refresh(entry);
    } else if (reopened || !previous || (previous.hidden && previous.requestText !== entry.content)) {
      byId("request-history-toggle")?.remove();
      const history = requestHistory(entry);
      history.requestText = entry.content;
      previous?.remove();
      part("detail-content").classList.remove("ui-divided");
      part("detail-content").parentElement.classList.add("ui-stack");
      part("detail-content").before(history);
    }
  }
  const content = document.createElement('div');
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
  if (reopened) part('detail-content').replaceChildren(...content.childNodes);
  else mergeDocument(part('detail-content'), [...content.children]);
  renderMetadata(entry, part('detail-metadata'));
}

function renderSettings(hidden) {
  byId('awi-settings').hidden = hidden;
  byId('settings-button').hidden = hidden;
  wiState.detailChosen = changedSettings();
  renderDestinationOptions();
  for (const [key, {saved, control, property}] of Object.entries(AWI_SETTINGS)) {
    byId(control)[property] = wiState.detailChosen[key] ?? saved(wiState.currentEntry);
  }
}

// 読み上げは、隠した要素の文も入力欄の説明として読むため、出さない時は文も消す。 pyfltr: allow-comment(外部制約)
function setHint(id, text) {
  byId(id).textContent = text;
  byId(id).hidden = !text;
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
  const historyToggle = byId('request-history-toggle');
  if (historyToggle && wiState.currentEntry?.kind !== 'uwi') {
    byId("request-history").hidden = editing || historyToggle.getAttribute("aria-expanded") !== "true";
    historyToggle.hidden = editing;
  }
  if (!editing) editAttachments.reset();
  byId('cancel-detail-edit-button').hidden = !editing;
  const answering = !mutating && answerableEntry(wiState.currentEntry);
  const thread = wiState.currentEntry?.thread === true;
  const editingAnswer = answering && wiState.editingPostId !== '';
  const report = wiState.currentEntry?.report === true;
  const word = answerWord(wiState.currentEntry);
  byId('answer-panel').hidden = !answering;
  if (answering) renderAnswerChoices(wiState.currentEntry);
  byId('answer-panel').setAttribute('aria-label', report ? '報告の確認' : word === '返信' ? '返信' : '質問への回答');
  byId('answer-input-label').textContent = word === '返信' ? '返信' : '質問への回答';
  byId('answer-row').hidden = report && !thread;
  const posted = hasPreviousAnswer(wiState.currentEntry) || wiState.currentEntry?.answer_editable === true;
  byId('answer-input').placeholder = posted && !editingAnswer ? `新しい${word}を入力` : `${word}を入力`;
  byId('save-answer-button').textContent = thread ? '送信' : `${word}を保存`;
  const answered = wiState.currentEntry?.answered === true;
  byId('answer-input').required = !answered && !report;
  setHint('answer-clear-hint', thread
    ? editingAnswer ? `最後の${word}を書き換えています。空にして送信すると取り消せます。` : ''
    : answered ? '空にして保存すると未回答に戻ります。' : '');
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
  const waitText = answering && mutable ? reportWaitText(wiState.currentEntry) : '';
  setHint('confirm-report-hint', waitText);
  document.querySelector('.detail-footer-end').hidden = waiting;
  byId('user-comment-panel').hidden = !commenting;
  byId('detail-dialog').toggleAttribute('data-stable-height', commenting);
  byId('detail-view').toggleAttribute('data-grow', commenting);
  setHint('user-comment-input-hint', wiState.currentEntry?.user_comment == null ? '' : '空にして保存すると、ユーザーコメント節を削除する。');
  byId('decision-panel').hidden = decisionAction === '';
  byId('decision-panel').dataset.action = decisionAction;
  if (decisionAction) byId('decision-heading').textContent = decisionAction === 'adopt' ? '採用' : '却下';
  byId('edit-button').hidden = mutating || !wiState.currentEntry || !EDITABLE_STATES.has(wiState.currentEntry.state);
  byId('user-comment-button').hidden = mutating || wiState.currentEntry?.user_comment_editable !== true;
  byId('adopt-button').hidden = mutating || !mutable || report;
  byId('reject-button').hidden = mutating || !mutable || wiState.currentEntry.kind !== 'awi';
  byId('hold-button').hidden = mutating || !(processable || terminal);
  byId('unhold-button').hidden = mutating || !held;
  renderSettings(mutating || wiState.currentEntry?.kind !== 'awi' || !SETTABLE_STATES.has(wiState.currentEntry.state));
  byId('return-to-inbox-button').hidden = mutating || !(terminal || wiState.currentEntry?.state === 'processing');
  byId('delete-button').hidden = mutating || !deletable;
  byId('save-entry-button').hidden = !editing;
  byId('save-user-comment-button').hidden = !commenting;
  byId('cancel-decision-button').hidden = !decisionAction;
  byId('confirm-adopt-button').hidden = decisionAction !== 'adopt';
  byId('confirm-reject-button').hidden = decisionAction !== 'reject';
  const more = byId('detail-more');
  if (more.dataset.answering !== String(answering)) {
    more.open = false;
  }
  more.dataset.answering = String(answering);
  const extra = more.querySelector('.detail-more-actions');
  const edit = byId('edit-button');
  const adopt = byId('adopt-button');
  if (extra.contains(edit) !== answering) {
    if (answering) extra.prepend(adopt, edit);
    else byId('user-comment-button').after(adopt, edit);
  }
  more.hidden = waiting || !Array.from(more.querySelectorAll('button')).some(button => !button.hidden);
  syncDetailMutationAvailability();
  edit.className = answering ? 'button-secondary' : 'button-primary';
  if (!editing) setFieldError(byId('edit-content'), byId('edit-content-error'), '');
  if (!answering) setFieldError(byId('answer-input'), byId('answer-input-error'), '');
  if (!commenting) setFieldError(byId('user-comment-input'), byId('user-comment-input-error'), '');
}

export function confirmableEntry(entry) {
  return entry?.unconfirmed_reply === true || entry?.report === true && MUTABLE_STATES.has(entry.state);
}

export function answerableEntry(entry) {
  if (entry?.kind !== 'uwi') return false;
  return MUTABLE_STATES.has(entry.state) || (entry.thread === true && TERMINAL_STATES.has(entry.state)) ||
    wiState.displayMode === 'waiting';
}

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
  const key = JSON.stringify(choices);
  if (container.dataset.choices === key) return;
  container.dataset.choices = key;
  const restoreFocus = holdFocus(container, {fallback: () => byId('answer-input')});
  container.replaceChildren(...choices.map(value => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'button-secondary';
    button.textContent = value;
    button.addEventListener('click', () => {
      byId('answer-input').value = withChoice(byId('answer-input').value, value, choices);
      byId('answer-input').dispatchEvent(new Event('input', {bubbles: true}));
      byId('answer-input').focus();
      byId('answer-input').scrollTop = 0;
    });
    return button;
  }));
  restoreFocus();
}

function withChoice(text, chosen, choices) {
  const body = text.trim();
  const previous = choices.filter(choice => body === choice || body.startsWith(choice) && /[\s、。，．,.:：;；（(]/u.test(body[choice.length]))
    .sort((left, right) => right.length - left.length)[0];
  if (previous !== undefined) return chosen + body.slice(previous.length);
  return body ? `${chosen}\n\n${body}` : chosen;
}

export function answerWord(entry) {
  if (entry?.thread !== true) return '回答';
  if (TERMINAL_STATES.has(entry.state)) return '返信';
  const posts = Array.isArray(entry.posts) ? entry.posts : [];
  const lastAgent = posts.findLast(post => post.author === 'agent');
  return !lastAgent || lastAgent.kind === 'question' ? '回答' : '返信';
}
