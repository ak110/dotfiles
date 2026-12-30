import {mergeDocument, setBusy, setText} from "./common.js";
import {resetCopyButton} from "./copy_button.js";
import {REFERENCE, attachmentUrl} from "./wi_attachments.js";
import {AWI_SETTINGS, changedSettings, reportWaitText, syncDetailMutationAvailability} from "./wi_detail_controls.js";
import {editAttachments, enterAnswerEdit} from "./wi_detail_inputs.js";
import {api, scrollAreaOf, setFieldError} from "./wi_feedback.js";
import {holdFocus} from "./focus_keeper.js";
import {renderDestinationOptions} from "./wi_list.js";
import {entryStateText} from "./wi_list_render.js";
import {renderMetadata} from "./wi_metadata.js";
import {linkWiReferences, openTextAttachment} from "./wi_reference.js";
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
        if (/\.(txt|md)$/i.test(item.name)) {
          link.textContent = item.name;
          link.setAttribute('aria-haspopup', 'dialog');
          link.addEventListener('click', event => {
            if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            void openTextAttachment(link);
          });
        } else link.textContent = `${item.name} をダウンロード`;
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

export function rememberReadingPosition(trackParagraph = false, content = byId("detail-content")) {
  const panel = scrollAreaOf(content);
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
    const current = scrollAreaOf(content);
    if (paragraph?.isConnected && (current !== panel || width !== current.clientWidth)) {
      const rect = paragraph.getBoundingClientRect();
      const within = Math.max(0, fraction * rect.height - current.clientHeight / 8);
      current.scrollTop += rect.top - current.getBoundingClientRect().top + within;
    } else if (offset >= bounds.height) current.scrollTop = top;
    else current.scrollTop += content.getBoundingClientRect().top - current.getBoundingClientRect().top - offset;
  };
}

function syncDialogHeight(dialog, entry) {
  const commenting = dialog?.querySelector("#user-comment-panel:not([hidden])");
  dialog?.toggleAttribute("data-stable-height", Boolean(commenting || entry?.origin_parents?.length));
}

function rememberOriginReadingPosition(content) {
  const restore = rememberReadingPosition(false, content);
  const panel = scrollAreaOf(content);
  const bounds = panel.getBoundingClientRect();
  const visible = [];
  for (const node of content.querySelectorAll("p, li:not(.uwi-post), h1, h2, h3, h4, h5, h6, pre, tr")) {
    const rect = node.getBoundingClientRect();
    if (rect.height && rect.top < bounds.bottom && rect.bottom > bounds.top) visible.push([node, rect.top]);
  }
  return () => {
    for (const [node, top] of visible) {
      const rect = node.getBoundingClientRect();
      if (rect.height) {
        scrollAreaOf(content).scrollTop += rect.top - top;
        return;
      }
    }
    restore();
  };
}

export function renderOrigins(entry, content, reopened = false) {
  const body = content.parentElement.querySelector(".wi-origins");
  const error = content.parentElement.querySelector(".origin-error");
  const retry = error.querySelector("button");
  const query = new URLSearchParams();
  for (const name of entry.origin_parents ?? []) query.append("parent", name);
  const path = "/api/wi-origins?" + query;
  if (reopened || body.path !== path) {
    body.path = path;
    body.replaceChildren();
    body.hidden = error.hidden = true;
    body.failed = false;
    body.sections = [];
    body.load = null;
    setBusy(retry, false);
  }
  syncDialogHeight(content.closest("dialog"), entry);
  if (!query.size) return;

  async function load(prompt = false) {
    if (prompt) setBusy(retry, true);
    const request = api(path, {prompt}).catch(() => null);
    body.load = request;
    const result = await request;
    if (body.load !== request || !body.isConnected) return;
    setBusy(retry, false);
    const restore = body.editing ? null : rememberOriginReadingPosition(content);
    const missing = result?.missing ?? entry.origin_parents;
    const failed = missing.length > 0;
    if (!failed && document.activeElement === retry) content.closest(".dialog-body").focus({preventScroll: true});
    const stale = body.sections
      .filter(item => !result || missing.includes(item.filename))
      .map(item => ({...item, previous: true}));
    if (failed) {
      setText(error.querySelector("span"), stale.length ? "更新失敗。前回分を表示" : "元のAWIを取得できません");
      setText(error.querySelector(".ui-notice-text"), missing.join("\n"));
    }
    const sections = [...(result?.sections ?? []), ...stale];
    if (JSON.stringify(sections) !== JSON.stringify(body.sections)) {
      body.sections = sections;
      mergeDocument(body, sections.map(({html, filename, attachments, previous}) => {
        const item = document.createElement("section");
        item.className = "ui-stack";
        item.dataset.density = "compact";
        item.dataset.originFilename = filename;
        const heading = document.createElement("h3");
        heading.className = "section-heading";
        heading.textContent = (previous ? "元のAWI（前回分）: " : "元のAWI: ") + filename;
        const requestBody = document.createElement("div");
        requestBody.className = "entry-content markdown-body";
        requestBody.dataset.density = "compact";
        requestBody.innerHTML = html;
        requestBody.dataset.originText = normalizedOriginText(requestBody);
        renderAttachmentReferences(requestBody, {filename, attachments});
        item.append(heading, requestBody);
        linkWiReferences(item, entry);
        return item;
      }));
    }
    body.failed = failed;
    setOriginVisibility(body, body.editing);
    restore?.();
  }
  retry.onclick = () => {
    if (!retry.hasAttribute("aria-disabled")) void load(true);
  };
  void load();
}

const UTTERANCE_TIMESTAMP = /^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?:の発話|に書かれた発話)[:：]?$/;
const UTTERANCE_ORIGIN_WI = /^発話の元:\s*WI\s+(\S+)$/;

function normalizedOriginText(element) {
  return (element.textContent ?? "")
    .replace(REFERENCE, "")
    .split(/\r?\n/)
    .map(line => line.replace(/^\s*(?:>\s*)*(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+)?/, "").replaceAll("`", ""))
    .join("")
    .replace(/\s+/g, "");
}

function duplicateOriginQuote(postBody, originTexts) {
  const first = postBody.firstElementChild;
  if (!first) return [];
  const timestamp = first.tagName === "P" && UTTERANCE_TIMESTAMP.test(first.textContent.trim()) ? first : null;
  const quote = timestamp ? timestamp.nextElementSibling : first;
  if (quote?.tagName !== "BLOCKQUOTE") return [];
  const quoteText = quote.dataset.plainText ?? normalizedOriginText(quote);
  if (!quoteText || !originTexts.some(text => text.includes(quoteText))) return [];
  return timestamp ? [timestamp, quote] : [quote];
}

function syncDuplicateOriginQuotes(originsBody, content) {
  if (!originsBody || !content) return;
  const originTexts = originsBody.hidden
    ? []
    : [...originsBody.querySelectorAll(".markdown-body")]
        .map(node => node.dataset.originText ?? normalizedOriginText(node))
        .filter(Boolean);
  const originFilenames = new Set(
    originsBody.hidden
      ? []
      : [...originsBody.querySelectorAll(":scope > section")].map(section => section.dataset.originFilename).filter(Boolean),
  );
  for (const postBody of content.querySelectorAll(".uwi-post-body")) {
    for (const node of postBody.querySelectorAll("[data-origin-duplicate]")) {
      node.hidden = false;
      delete node.dataset.originDuplicate;
    }
    for (const node of duplicateOriginQuote(postBody, originTexts)) {
      node.hidden = true;
      node.dataset.originDuplicate = "";
    }
    const last = postBody.lastElementChild;
    const match = last?.tagName === "P" ? UTTERANCE_ORIGIN_WI.exec(last.textContent.trim()) : null;
    if (match && originFilenames.has(match[1])) {
      last.hidden = true;
      last.dataset.originDuplicate = "";
    }
  }
}

function setOriginVisibility(body, editing) {
  body.editing = editing;
  body.hidden = editing || !body.children.length;
  body.parentElement.querySelector(".origin-error").hidden = editing || !body.failed;
  syncDuplicateOriginQuotes(body, body.parentElement.querySelector(":scope > .entry-content"));
}

export function renderDetailView(entry, part) {
  const reopened = part('detail-filename').textContent !== entry.filename;
  if (part === byId && reopened) resetCopyButton(byId('detail-copy'));
  setText(part('detail-filename'), entry.filename);
  const status = part('detail-state');
  status.dataset.state = entry.state;
  status.textContent = entryStateText(entry);
  part('detail-view').hidden = false;
  renderOrigins(entry, part("detail-content"), reopened);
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
  for (const node of content.querySelectorAll(".uwi-post-body > blockquote")) {
    node.dataset.plainText = normalizedOriginText(node);
  }
  renderAttachmentReferences(content, entry);
  linkWiReferences(content, entry);
  if (part === byId) showAnswerEditControl(content, entry);
  const target = part('detail-content');
  syncDuplicateOriginQuotes(target.parentElement.querySelector('.wi-origins'), content);
  if (reopened) target.replaceChildren(...content.childNodes);
  else mergeDocument(target, [...content.children]);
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
  const origins = byId("detail-view")?.querySelector(".wi-origins");
  if (origins) setOriginVisibility(origins, editing);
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
  syncDialogHeight(byId("detail-dialog"), wiState.currentEntry);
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
