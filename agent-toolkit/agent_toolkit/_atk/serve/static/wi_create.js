import {
  UNDECIDED_REPO, byId, wiState
} from "./wi_state.js";
import {
  api, clearDialogMessages, closeDialog, deliverOperationFailure, deliverOperationMessage, firstInvalid,
  focusBelowAlert, openDialog, resolveFailure, runPending, setFieldError
} from "./wi_feedback.js";
import {
  SERVE_HOST, WI_ROOT, beginOperation, diagnostic, markDraftKept, markRestored, newRequestId, unansweredText
} from "./common.js";
import {
  clearFilters
} from "./wi_list.js";
import {
  createAttachmentInput, maskedNotice
} from "./wi_attachments.js";
import {createDraftOffer, draftSent, forgetDraft, readDraft, readDraftFiles, writeDraft, writeDraftFiles} from "./drafts.js";

const createAttachments = createAttachmentInput({
  prefix: 'create', dropZone: byId('create-dialog'),
  refusal: () => acceptsAttachments() ? '' : '一括登録では添付できません。'
});

function acceptsAttachments() {
  return byId('create-kind').value !== 'batch' && !isShowFormatCandidate(byId('create-content').value);
}

export function closeCreateDialog() {
  closeDialog(byId('create-dialog'), {read: true});
}

const CREATE_DRAFT = 'create';
const CREATE_FIELDS = ['create-kind', 'create-content', 'create-target', 'create-branch', 'create-scope',
  'create-question-type', 'create-choices'];
const createOffer = createDraftOffer(byId('create-kind').closest('.dialog-field'), () => {
  restoreCreateDraft();
  byId(['create-content', 'create-scope', 'create-choices'].find(id => byId(id).value) ?? 'create-content').focus();
});
let createFilesGeneration = 0;
let createFilesKept = true;
let createTextKept = false;

export function storeCreateDraft({sending = false} = {}) {
  const typed = ['create-content', 'create-scope', 'create-choices'].some(id => byId(id).value !== '');
  const confirmPlan = byId('create-confirm-plan').checked;
  const written = typed || createAttachments.hasPending();
  if (createOffer.waiting) {
    if (!written) return;
    createOffer.replaced();
    void writeDraftFiles(CREATE_DRAFT, []).catch(() => {});
  }
  if (!written && !confirmPlan) {
    createOffer.replaced();
    forgetDraft(CREATE_DRAFT);
    return;
  }
  const values = Object.fromEntries(CREATE_FIELDS.map(id => [id, byId(id).value]));
  createTextKept = writeDraft(CREATE_DRAFT, {values, confirmPlan, sending, ...createAttachments.draft()});
  markCreateKept(createTextKept && createFilesKept);
}

function markCreateKept(kept) {
  for (const id of [...CREATE_FIELDS, 'create-confirm-plan']) markDraftKept(byId(id), kept);
}

createAttachments.onEdit(async () => {
  const generation = ++createFilesGeneration;
  createFilesKept = false;
  storeCreateDraft();
  try {
    await writeDraftFiles(CREATE_DRAFT, await createAttachments.files());
  } catch {
    return;
  }
  if (generation !== createFilesGeneration) return;
  createFilesKept = true;
  if (byId('create-dialog').open) markCreateKept(createTextKept);
});

const unconfirmedCreation = draft => draft.sending ? '追加できたか確かめられていません。一覧にないことを確かめてから、追加してください。' : '';

function offerCreateDraft() {
  const draft = readDraft(CREATE_DRAFT);
  if (draft) createOffer.show(unconfirmedCreation(draft));
}

function refreshCreateOffer() {
  if (!createOffer.waiting) return;
  createOffer.hide();
  offerCreateDraft();
}

function restoreCreateDraft() {
  const draft = readDraft(CREATE_DRAFT);
  createFilesKept = true;
  createOffer.restored(draft ? unconfirmedCreation(draft) : '');
  if (!draft) return;
  const target = draft.values['create-target'];
  if (target && ![...byId('create-target').options].some(option => option.value === target)) {
    byId('create-target').append(new Option(target, target));
  }
  const branch = draft.values['create-branch'] || '';
  byId('create-branch').replaceChildren(new Option(branch, branch));
  for (const id of CREATE_FIELDS) byId(id).value = draft.values[id];
  byId('create-confirm-plan').checked = draft.confirmPlan;
  updateCreateFields();
  createAttachments.restore(null, draft, readDraftFiles(CREATE_DRAFT));
  markCreateKept(true);
  markRestored(byId('create-content'));
}

export function changeCreateKind() {
  clearCreateErrors();
  updateCreateFields();
}

function clearCreateErrors() {
  clearDialogMessages('create');
  resolveFailure('create');
  createAttachments.showError('');
}

function resetCreateForm() {
  byId('create-kind').value = 'awi';
  byId('create-content').value = '';
  createAttachments.reset();
  byId('create-target').value = '';
  byId('create-branch').replaceChildren();
  createOffer.hide();
  byId('create-scope').value = '';
  byId('create-question-type').value = 'yes-no';
  byId('create-choices').value = '';
  byId('create-confirm-plan').checked = false;
  setFieldError(byId('create-content'), byId('create-content-error'), '');
  setFieldError(byId('create-target'), byId('create-target-error'), '');
  setFieldError(byId('create-choices'), byId('create-choices-error'), '');
  updateCreateFields();
}

export function updateCreateFields() {
  const kind = byId('create-kind').value;
  const isBatch = kind === 'batch';
  const showFormatHint = !isBatch && isShowFormatCandidate(byId('create-content').value);
  const isUwi = kind === 'uwi';
  const isAwi = kind === 'awi';
  byId('create-target').options[0].textContent = isUwi ? '選択してください' : 'おまかせ';
  const isChoice = isUwi && !showFormatHint && byId('create-question-type').value === 'choice';
  byId('awi-fields').hidden = !isAwi || showFormatHint;
  byId('uwi-fields').hidden = !isUwi || showFormatHint;
  byId('choice-fields').hidden = !isChoice;
  byId('create-repo-fields').hidden = isBatch || showFormatHint;
  byId('create-content-label').textContent = isBatch || showFormatHint ? 'show形式テキスト' : '本文';
  if (!isChoice || choiceValues().length >= 2) {
    setFieldError(byId('create-choices'), byId('create-choices-error'), '');
  }
  createAttachments.setAccepting(acceptsAttachments());
  updateCreateBranchChoices();
}

function showDestinationError(select, message, ready) {
  const error = byId(`${select.id}-error`);
  if ((message && !ready) || error.textContent === message) return;
  setFieldError(select, error, message);
  if (message && document.activeElement === select) {
    select.closest('.ui-field').scrollIntoView({block: 'nearest', behavior: 'instant'});
  }
}

export function updateCreateBranchChoices() {
  const target = byId('create-target');
  const repo = target.value;
  const {values, ready} = wiState.registeredRepos;
  const hidden = byId('create-repo-fields').hidden;
  const missingRepo = repo && !values.includes(repo);
  const previous = target.querySelector('option:disabled:not(:checked)');
  previous?.remove();
  if (missingRepo) target.selectedOptions[0].disabled = true;
  if (repo || previous || hidden || byId('create-kind').value !== 'uwi') {
    showDestinationError(target, !hidden && missingRepo
      ? 'このリポジトリは選べません。対象リポジトリを選び直してください。' : '', ready);
  }

  const select = byId('create-branch');
  const settings = wiState.branchRegistry[repo];
  const current = select.value;
  const branches = settings?.branches ?? [];
  const missing = current && !branches.includes(current);
  const shown = missing ? [...branches, current] : branches;
  if (missing && !settings) shown.unshift('');
  if ([...select.options].map(option => option.value).join('\n') !== shown.join('\n')) {
    select.replaceChildren(...shown.map(branch => new Option(branch || '指定なし', branch)));
  }
  select.value = current || settings?.default_branch || '';
  if (select.value) select.selectedOptions[0].disabled = Boolean(missing);
  const field = byId('create-branch-fields');
  for (const input of [target, select]) {
    input.nextElementSibling.textContent = input.selectedOptions[0]?.label ?? '';
  }
  const hideBranch = hidden || Boolean(missingRepo) || !shown.length;
  if (hideBranch && !hidden && document.activeElement === select) {
    target.focus();
    target.closest('.ui-field').scrollIntoView({block: 'nearest', behavior: 'instant'});
  }
  field.hidden = hideBranch;
  showDestinationError(select, !field.hidden && missing
    ? 'このブランチは選べません。ブランチを選び直してください。' : '', wiState.branchesReady);
}

// サーバーの`is_show_batch_format`と同じく、先頭エントリより前に構造行（空行・種別見出し・target_repo見出し）だけを許す。
// pyfltr: allow-comment(連動先)
function isShowFormatCandidate(content) {
  const lines = content.replace(/\r\n?/g, '\n').split('\n');
  const first = lines.findIndex((line, index) => /^### \S+\.md(?: \[[^\]]*\])?$/.test(line) && lines[index + 1] === '---');
  return first >= 0 && lines.slice(0, first).every(line => !line || /^# (?:awi|uwi)$/.test(line) || /^## target_repo: .*$/.test(line));
}

function choiceValues() {
  return byId('create-choices').value.split(/\r?\n/).map(item => item.trim()).filter(Boolean);
}

export function updateCreateChoices() {
  if (choiceValues().length >= 2) setFieldError(byId('create-choices'), byId('create-choices-error'), '');
}

export function openCreateDialog(origin = null) {
  resetCreateForm();
  offerCreateDraft();
  clearDialogMessages('create');
  openDialog(byId('create-dialog'), origin || document.activeElement, byId('create-content'));
}

const IGNORED_SINGLE_FIELD_LABELS = {
  target_repo: '対象リポジトリ',
  target_branch: 'ブランチ',
  scope: '確認範囲',
  question_type: '回答形式',
  choices: '選択肢',
  confirm_plan: '方針を確認してから進める',
};

function createResultMessage(isBatch, result, filenames, skipped) {
  const warnings = Array.isArray(result.warnings) ? result.warnings : [];
  const renamed = Object.entries(result.mapping || {}).filter(([original, saved]) => original !== saved);
  const autoBatch = !isBatch && result.batch === true;
  const ignored = Array.isArray(result.ignored_fields) ? result.ignored_fields : [];
  const summary = isBatch || autoBatch
    ? (autoBatch ? 'show形式のため一括登録: ' : '') +
      `取り込み${filenames.length}件。` +
      (skipped.length ? `${skipped.length}件スキップ（同名の既存項目と保存内容が一致）: ${skipped.join('、')}。` : '') +
      (renamed.length ? `改名: ${renamed.map(([original, saved]) => `${original} -> ${saved}`).join('、')}` : '') +
      (ignored.length
        ? ` 使わなかった入力欄: ${ignored.map(name => IGNORED_SINGLE_FIELD_LABELS[name] || name).join('、')}`
        : '')
    : (filenames[0] ? `${filenames[0]}を追加しました。` : '項目を追加しました。') + maskedNotice(result);
  return warnings.length
    ? `${summary} 警告: ${warnings.join('、')} ${diagnostic('WI', SERVE_HOST, `${WI_ROOT} / 項目登録`, '')}`
    : summary;
}

let unansweredCreation = null;

async function sendCreation(path, payload, timing) {
  const content = JSON.stringify([path, payload]);
  const notice = byId('create-retry');
  if (unansweredCreation?.content !== content) {
    unansweredCreation = {
      content, id: newRequestId(),
      onResend() {
        notice.textContent = `${SERVE_HOST}から応答がないため、自動で送り直しています。追加が二重になることはありません。`;
        notice.hidden = false;
      }
    };
  }
  try {
    const result = await api(path, {method: 'POST', body: JSON.stringify(payload), timing, creation: unansweredCreation});
    unansweredCreation = null;
    return result;
  } catch (error) {
    if (error.status !== undefined) unansweredCreation = null;
    throw error;
  } finally {
    notice.hidden = true;
  }
}

export async function createEntry(event) {
  event.preventDefault();
  if (wiState.pendingOperations.has('create')) return;
  clearCreateErrors();
  const type = byId('create-kind').value;
  const isBatch = type === 'batch';
  const rawContent = byId('create-content').value;
  const message = rawContent.trim();
  const targetRepo = byId('create-target').value.trim();
  const choices = choiceValues();
  const showFormatHint = isShowFormatCandidate(rawContent);
  if (!targetRepo) setFieldError(byId('create-target'), byId('create-target-error'), '');
  updateCreateBranchChoices();
  if (targetRepo && !isBatch && !showFormatHint &&
      (!wiState.registeredRepos.ready || !wiState.branchesReady)) {
    setFieldError(byId('create-target'), byId('create-target-error'),
      '最新の候補を取得できていません。取得後にもう一度追加してください。');
  }
  setFieldError(
    byId('create-content'), byId('create-content-error'),
    message ? '' : (isBatch ? 'show形式テキストを入力してください。' : '本文を入力してください。')
  );
  const choiceInvalid = !showFormatHint && type === 'uwi' && byId('create-question-type').value === 'choice' && choices.length < 2;
  setFieldError(byId('create-choices'), byId('create-choices-error'), choiceInvalid ? '選択肢を2件以上入力してください。' : '');
  if (firstInvalid([byId('create-content'), byId('create-target'), byId('create-branch'), byId('create-choices')])) return;
  if (!acceptsAttachments() && createAttachments.hasPending()) {
    createAttachments.showError('一括登録では添付を保存できません。添付を外してから追加してください。');
    return;
  }
  const payload = isBatch ? {text: rawContent} : {type, messages: [message], raw_text: rawContent};
  if (!isBatch) {
    if (targetRepo) payload.target_repo = targetRepo;
    else if (type === 'awi' && !showFormatHint) payload.target_repo = UNDECIDED_REPO;
    if (!byId('create-branch-fields').hidden && byId('create-branch').value) {
      payload.target_branch = byId('create-branch').value;
    }
    if (type === 'awi' && byId('create-confirm-plan').checked) {
      payload.confirm_plan = true;
    }
    if (type === 'uwi') {
      const scope = byId('create-scope').value.trim();
      if (scope) payload.scope = scope;
      payload.question_type = byId('create-question-type').value;
      if (payload.question_type === 'choice') payload.choices = choices;
    }
  }
  const operation = beginOperation('wi', 'mutation:create', {trigger: 'click'});
  let outcome = 'ok';
  storeCreateDraft({sending: true});
  const sent = draftSent(CREATE_DRAFT);
  try {
    const result = await (runPending('create', {
      container: byId('create-form'), button: byId('create-submit-button')
    }, async () => sendCreation(isBatch ? '/api/entries/batch' : '/api/entries',
      {...payload, ...await createAttachments.payload()}, operation.timing)));
    sent.forget();
    closeDialog(byId('create-dialog'));
    await (clearFilters({timing: operation.timing}));
    const filenames = Array.isArray(result.filenames) ? result.filenames : [];
    const skipped = Array.isArray(result.skipped) ? result.skipped : [];
    deliverOperationMessage(createResultMessage(isBatch, result, filenames, skipped), false, [...filenames, ...skipped]);
  } catch (error) {
    const place = byId('create-dialog').open ? 'near' : 'both';
    if (error.payload?.code === 'sync_incomplete') {
      outcome = 'sync-incomplete';
      sent.forget();
      refreshCreateOffer();
      await clearFilters({timing: operation.timing});
      deliverOperationFailure(error, {key: 'create', target: '', place});
      return;
    }
    outcome = 'error';
    const refused = error.wiReason === undefined || error.status !== undefined && !error.outcomeUnknown;
    if (refused) {
      sent.revise({sending: false});
      refreshCreateOffer();
    }
    if (error.payload?.code === 'missing_target_repo' && byId('create-dialog').open) {
      const select = byId('create-target');
      const hasTargets = select.options.length > 1;
      const hint = hasTargets ? '登録済みの対象リポジトリを選んでください。' :
        '選べるリポジトリがありません。本文先頭のfrontmatterにtarget_repoを指定してください。';
      setFieldError(select, byId('create-target-error'), hint);
      if (hasTargets) firstInvalid([select]);
      else byId('create-content').focus();
      return;
    }
    deliverOperationFailure(error, {
      key: 'create', target: '', place,
      prefix: '項目を追加できませんでした。 ',
      unanswered: unansweredText('項目を追加できた', '入力は残っています。一覧にないことを確かめてから、もう一度追加してください。')
    });
    if (byId('create-dialog').open) focusBelowAlert(byId('create-content'), byId('create-alert'));
  } finally {
    operation.end(outcome);
  }
}
