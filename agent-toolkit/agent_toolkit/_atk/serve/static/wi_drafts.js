import {markDraftKept, markRestored} from "./common.js";
import {createDraftOffer, draftKeys, draftSent, forgetDraft, readDraft, readDraftFiles, writeDraft, writeDraftFiles} from "./drafts.js";
import {revealActions} from "./wi_feedback.js";
import {byId, wiState} from "./wi_state.js";

export function bindFieldDraft({control, before = control, attachments = null, key, base, changed, editingPost = () => undefined, restore}) {
  let filesKept = true;
  let textKept = false;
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
    post = undefined;
    filesKept = true;
    filesGeneration += 1;
    offer.hide();
  }
  function store() {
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
  let inputEnd;
  control.addEventListener('input', () => {
    inputEnd = control.selectionStart;
    store();
  });
  async function moveLateText(source, filename, edited, next) {
    const draft = edited && next ? readDraft(source) : null;
    const destination = `answer-edit:${filename}:${next}`;
    if (draft?.post !== edited || next === edited || readDraft(destination) || !writeDraft(destination, {...draft, post: next, base: next})) return;
    if (key() === source) {
      wiState.editingPostId = next;
      post = next;
    }
    try {
      if (draft.files?.length) await writeDraftFiles(destination, await readDraftFiles(source));
      forgetDraft(source);
    } catch {
      // 添付を移せなければ、元の下書きを残す。 pyfltr: allow-comment(判断の理由)
    }
  }
  return {
    store,
    hide,
    read,
    offer: () => offer.show(),
    forget: () => forgetDraft(key()),
    fill(draft, entry, detail = '') {
      const target = key();
      post = draft.post;
      control.value = draft.text;
      attachments?.restore(entry, draft, readDraftFiles(target));
      filesKept = true;
      markRestored(control);
      offer.restored(detail);
    },
    prepareSave({content, answer}) {
      const remaining = attachments.pendingAfterSave();
      return () => {
        const later = remaining();
        const value = control.value;
        if (value === (content ?? answer) && !hasFiles(later)) return this.sent();
        later.post = editingPost();
        later.base = content ?? base();
        later.text = content !== undefined || later.post || later.removed.length ? value : unsentAnswer(answer, value, inputEnd);
        return this.sent(later);
      };
    },
    sent(later) {
      const target = key();
      const filename = wiState.currentEntry?.filename;
      const edited = editingPost();
      const sent = offer.waiting ? null : draftSent(target);
      const sendingReply = !later && target.startsWith('answer:') && wiState.currentEntry?.thread;
      const finish = async result => {
        if (later) {
          for (const name of later.removed) {
            if (result?.added_hashes?.[name]) later.hashes[name] = result.added_hashes[name];
          }
          const next = (later.post || later.removed.length) && result?.saved_post_id;
          if (!sent?.revise(later, {create: true})) return;
          if (!later.files.length) void writeDraftFiles(target, []).catch(() => {});
          if (next && next !== later.post) {
            const destination = `answer-edit:${filename}:${next}`;
            const files = later.files.length ? await readDraftFiles(target) : [];
            if (readDraft(destination) || !sent.revise(later)) return;
            if (!writeDraft(destination, {...later, post: next, base: next})) return;
            try {
              if (files.length) await writeDraftFiles(destination, files);
              sent.forget();
            } catch {
              forgetDraft(destination);
            }
          }
        } else if (sent) {
          sent.forget();
          await moveLateText(target, filename, edited, result?.saved_post_id);
        }
        if (offer.waiting && !read()) offer.replaced();
      };
      return {
        send: async request => {
          if (sendingReply) sent?.revise({sending: true});
          try {
            const result = await request();
            await finish(result);
            return result;
          } catch (error) {
            if (error.payload?.code === 'sync_incomplete') await finish(error.payload);
            else if (sendingReply) sent?.revise({sending: false});
            throw error;
          }
        }
      };
    }
  };
}

function unsentAnswer(sent, value, caret) {
  const added = value.length - sent.length;
  if (added <= 0) return value;
  const inserted = end => end >= added && value.slice(0, end - added) + value.slice(end) === sent;
  if (inserted(caret)) return value.slice(caret - added, caret);
  let end = value.length;
  while (end > added && value[end - 1] === sent[end - added - 1]) end--;
  return inserted(end) ? value.slice(end - added, end) : value;
}

const sameText = (left, right) => (left ?? '').trim() === (right ?? '').trim();

const hasFiles = draft => Boolean(draft.files?.length || draft.removed?.length);

export function answerDraftSaved(entry, draft) {
  if (entry.thread !== true) return sameText(entry.answer, draft.text);
  if (!draft.sending || !entry.posts?.some(post => post.id === draft.base)) return false;
  const first = newPosts(entry, draft)[0];
  return first?.author === 'user' && first.kind === 'answer' && sameText(first.body, draft.text);
}

export function editDraftSaved(entry, draft) {
  return entry.content === draft.text && !hasFiles(draft);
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
  if (draft) decisionDraft.offer();
}
