import {markDraftKept, markRestored} from "./common.js";
import {createDraftOffer, draftKeys, draftSent, forgetDraft, readDraft, readDraftFiles, writeDraft, writeDraftFiles} from "./drafts.js";
import {revealActions} from "./wi_feedback.js";
import {byId, wiState} from "./wi_state.js";

export function bindFieldDraft({control, before = control, attachments = null, key, base, changed, editingPost = () => undefined, restore}) {
  let filesKept = true;
  let textKept = false;
  let sentFiles = null;
  let filesGeneration = 0;
  let post;
  const read = () => key() ? readDraft(key()) : null;
  const offer = createDraftOffer(before, () => {
    const draft = read();
    if (draft) restore(draft);
    else hide();
    control.focus();
  });
  function hide() {
    sentFiles = null;
    post = undefined;
    offer.hide();
  }
  function store() {
    sentFiles = null;
    const target = key();
    if (!target) return;
    if (!changed()) {
      if (offer.waiting) return;
      post = undefined;
      offer.replaced();
      forgetDraft(target);
      return;
    }
    if (offer.waiting) {
      offer.replaced();
      void writeDraftFiles(target, []).catch(() => {});
    }
    post ??= editingPost();
    textKept = writeDraft(target, {text: control.value, base: base(), post, ...attachments?.draft()});
    markDraftKept(control, textKept && filesKept);
  }
  attachments?.onEdit(async () => {
    const target = key();
    const generation = ++filesGeneration;
    filesKept = false;
    store();
    try {
      await writeDraftFiles(target, await attachments.files());
    } catch {
      return;
    }
    if (generation !== filesGeneration) return;
    filesKept = true;
    if (key() === target) markDraftKept(control, textKept);
  });
  control.addEventListener('input', store);
  return {
    store,
    hide,
    read,
    offer: () => offer.show(),
    forget: () => forgetDraft(key()),
    filesSavedIn: entry => filesSavedIn(entry, {...attachments.draft(), sending: Boolean(sentFiles)}),
    fill(draft, entry, detail = '') {
      const target = key();
      post = draft.post;
      control.value = draft.text;
      attachments?.restore(entry, draft, readDraftFiles(target));
      filesKept = true;
      markRestored(control);
      offer.restored(detail);
    },
    sent() {
      const sent = offer.waiting ? null : draftSent(key());
      const forget = () => {
        sent?.forget();
        if (offer.waiting && !read()) offer.replaced();
      };
      return {
        send: async request => {
          const firstUpload = sent && attachments?.hasPending() && !sentFiles;
          if (firstUpload) {
            sentFiles = sent;
            sent.revise({sending: true});
          }
          try {
            const result = await request();
            forget();
            return result;
          } catch (error) {
            if (error.payload?.code === 'sync_incomplete') forget();
            else if (firstUpload && error.status !== undefined && !error.outcomeUnknown) {
              if (sentFiles === sent) sentFiles = null;
              sent.revise({sending: false});
            }
            throw error;
          }
        },
        confirm: matches => entry => {
          const saved = matches(entry);
          if (saved) forget();
          return saved;
        }
      };
    }
  };
}

const sameText = (left, right) => (left ?? '').trim() === (right ?? '').trim();

function filesSavedIn(entry, {files = [], removed = [], sending}) {
  if (files.length && !sending) return false;
  const found = new Map((entry.attachments ?? []).map(item => [item.name, item]));
  // 秘匿値を伏せて保存した添付は、送った時と大きさが違う。 pyfltr: allow-comment(判断の理由)
  const matches = item => found.get(item.name)?.size === item.size || found.get(item.name)?.masked === true;
  return files.every(matches) && removed.every(name => !found.has(name));
}

export function answerDraftSaved(entry, draft, editedPost) {
  if (entry.thread !== true) return sameText(entry.answer, draft.text);
  const posts = entry.posts ?? [];
  if (editedPost && !draft.text.trim()) return !posts.some(post => post.id === editedPost);
  return filesSavedIn(entry, draft) && [...newPosts(entry, draft), ...posts.filter(post => post.id === editedPost)]
    .some(post => post.author === 'user' && post.kind === 'answer' && sameText(post.body, draft.text));
}

export function editDraftSaved(entry, draft) {
  return [draft.text, `${draft.text}\n`].includes(entry.content) && filesSavedIn(entry, draft);
}

function newPosts(entry, draft) {
  const posts = entry.posts ?? [];
  return posts.slice(posts.findIndex(post => post.id === draft.base) + 1);
}

export function answerDraftDetail(entry, draft, editedPost) {
  if (entry.thread !== true) return draft.base === (entry.answer || '') ? '' : '書いた後に、保存済みの回答が変わっています。';
  if (editedPost && !wiState.editingPostId && draft.post !== '') return '直していた投稿はもう直せないため、新しい投稿として送れます。';
  return newPosts(entry, draft).some(post => post.author === 'agent') ? '書いた後に、エージェントの新しい投稿が届いています。' : '';
}

export function answerDraftTarget(entry) {
  if (entry.thread !== true) return {key: `answer:${entry.filename}`, post: ''};
  const prefix = `answer-edit:${entry.filename}:`;
  const editable = entry.answer_editable === true ? entry.posts?.at(-1)?.id : '';
  const post = wiState.editingPostId ||
    draftKeys(prefix).map(name => name.slice(prefix.length)).find(name => name !== editable);
  return post ? {key: prefix + post, post} : {key: `answer:${entry.filename}`, post: ''};
}

export const commentDraft = bindFieldDraft({
  control: byId('user-comment-input'),
  key: () => wiState.currentEntry && !byId('user-comment-panel').hidden ? `comment:${wiState.currentEntry.filename}` : '',
  base: () => wiState.currentEntry.user_comment || '',
  changed: () => byId('user-comment-input').value !== (wiState.currentEntry.user_comment || ''),
  restore: draft => {
    const {currentEntry: entry} = wiState;
    commentDraft.fill(draft, entry, draft.base === (entry.user_comment || '') ? '' : '書いた後に、保存済みのコメントが変わっています。');
    revealActions(byId('user-comment-input'));
  }
});

export const decisionDraft = bindFieldDraft({
  control: byId('decision-note'),
  before: byId('decision-heading').parentElement,
  key: () => wiState.currentEntry && !byId('decision-panel').hidden
    ? `${byId('decision-panel').dataset.action}:${wiState.currentEntry.filename}` : '',
  base: () => '',
  changed: () => byId('decision-note').value !== '',
  restore: draft => decisionDraft.fill(draft, wiState.currentEntry)
});

export function offerCommentDraft() {
  commentDraft.hide();
  const draft = commentDraft.read();
  if (!draft) return;
  if (sameText(wiState.currentEntry.user_comment, draft.text)) commentDraft.forget();
  else commentDraft.offer();
}

export function offerDecisionDraft() {
  decisionDraft.hide();
  const draft = decisionDraft.read();
  const returned = wiState.returnedDecision === byId('decision-panel').dataset.action;
  wiState.returnedDecision = '';
  if (!draft) return;
  if (returned) decisionDraft.fill(draft, wiState.currentEntry);
  else decisionDraft.offer();
}
