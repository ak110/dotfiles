// WIの詳細の入力欄（回答・ファイル全体・ユーザーコメント・採否のメモ）の書きかけを、WIと欄ごとに残す。 pyfltr: allow-comment
import {markDraftKept} from "./common.js";
import {createDraftNotice, draftKeys, draftSent, draftUndo, forgetDraft, readDraft, readDraftFiles, writeDraft, writeDraftFiles} from "./drafts.js";
import {byId, wiState} from "./wi_state.js";

// `key`は今の入力の保存先（なければ空）、`base`は書き始めた時の保存済みの内容、`changed`は保存済みの内容との違いの有無、 pyfltr: allow-comment
// `reset`は欄を保存済みの内容へ戻す処理、`resume`は残した書きかけを欄へ戻す処理を渡す。 pyfltr: allow-comment
export function bindFieldDraft({control, before = control, attachments = null, key, base, changed, reset, resume}) {
  let filesKept = true;
  let filesGeneration = 0;
  const notice = createDraftNotice(before, async () => {
    const target = key();
    const undo = draftUndo(target, () => {
      // 待つ間に別のWIか欄へ移っていたら、次に開いた時に戻す。 pyfltr: allow-comment
      if (key() !== target) return;
      resume();
      control.focus();
    });
    forgetDraft(target);
    await reset();
    control.focus();
    return key() === target && !changed() ? undo : null;
  });
  function store() {
    const target = key();
    if (!target) return;
    if (!changed()) {
      notice.hide();
      forgetDraft(target);
      return;
    }
    notice.written();
    const kept = writeDraft(target, {text: control.value, base: base(), ...attachments?.draft()});
    markDraftKept(control, kept && filesKept);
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
    if (key() === target) store();
  });
  control.addEventListener('input', store);
  return {
    store,
    hide: notice.hide,
    read: () => key() ? readDraft(key()) : null,
    forget: () => forgetDraft(key()),
    restore(draft, entry, detail = '') {
      const target = key();
      control.value = draft.text;
      attachments?.restore(entry, draft, readDraftFiles(target));
      filesKept = true;
      markDraftKept(control, true);
      notice.show(detail);
    },
    // 保存の要求を包み、保存できたと分かった時に、送った書きかけを消す。 pyfltr: allow-comment
    sent() {
      const forget = draftSent(key());
      return {
        send: async request => {
          try {
            const result = await request();
            forget();
            return result;
          } catch (error) {
            if (error.payload?.code === 'sync_incomplete') forget();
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

function filesSavedIn(entry, {files = [], removed = []}) {
  const sizes = new Map((entry.attachments ?? []).map(item => [item.name, item.size]));
  return files.every(item => sizes.get(item.name) === item.size) && removed.every(name => !sizes.has(name));
}

// 会話では、書き始めた後に増えた自分の投稿か、書き換えていた投稿が同じ文なら、保存済みとみなす。 pyfltr: allow-comment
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

// 戻した書きかけと、今の保存済みの内容の違いを伝える文。 pyfltr: allow-comment
export function answerDraftDetail(entry, draft, editedPost) {
  if (entry.thread !== true) return draft.base === (entry.answer || '') ? '' : '書いた後に、保存済みの回答が変わっています。';
  if (editedPost && !wiState.editingPostId) return '直していた投稿はもう直せないため、新しい投稿として送れます。';
  return newPosts(entry, draft).some(post => post.author === 'agent') ? '書いた後に、エージェントの新しい投稿が届いています。' : '';
}

// 今の回答欄の保存先。会話では投稿の書き換えごとに分ける。 pyfltr: allow-comment
// 直せなくなった投稿の書きかけは、新しい投稿の書きかけより先に、新しい投稿として出す。 pyfltr: allow-comment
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
  reset: () => { byId('user-comment-input').value = wiState.currentEntry.user_comment || ''; },
  resume: restoreCommentDraft
});

export const decisionDraft = bindFieldDraft({
  control: byId('decision-note'),
  key: () => wiState.currentEntry && !byId('decision-panel').hidden
    ? `${byId('decision-panel').dataset.action}:${wiState.currentEntry.filename}` : '',
  base: () => '',
  changed: () => byId('decision-note').value !== '',
  reset: () => { byId('decision-note').value = ''; },
  resume: restoreDecisionDraft
});

export function restoreCommentDraft() {
  const {currentEntry: entry} = wiState;
  const draft = commentDraft.read();
  if (!draft) return;
  if (sameText(entry.user_comment, draft.text)) {
    commentDraft.forget();
    return;
  }
  commentDraft.restore(draft, entry, draft.base === (entry.user_comment || '') ? '' : '書いた後に、保存済みのコメントが変わっています。');
}

export function restoreDecisionDraft() {
  const draft = decisionDraft.read();
  if (draft) decisionDraft.restore(draft, wiState.currentEntry);
}
