import {
  byId, wiState
} from "./wi_state.js";
import {
  api, clearDialogMessages, closeDialog, deliverOperationFailure, deliverOperationMessage, firstInvalid,
  focusBelowAlert, openDialog, runPending, setFieldError
} from "./wi_feedback.js";
import {
  SERVE_HOST, WI_ROOT, beginOperation, diagnostic
} from "./common.js";
import {
  clearFilters
} from "./wi_list.js";
import {
  createAttachmentInput
} from "./wi_attachments.js";

const createAttachments = createAttachmentInput({
  prefix: 'create', dropZone: byId('create-dialog'),
  refusal: () => acceptsAttachments() ? '' : '一括登録では添付できません。'
});

function acceptsAttachments() {
  return byId('create-kind').value !== 'batch' && !isShowFormatCandidate(byId('create-content').value);
}

export function closeCreateDialog() {
  const typed = ['create-content', 'create-scope', 'create-choices'].some(id => byId(id).value !== '');
  const unsaved = typed || byId('create-confirm-plan').checked || createAttachments.hasPending();
  if (unsaved && !wiState.pendingOperations.has('create') && !window.confirm('変更した入力を破棄しますか？')) return;
  closeDialog(byId('create-dialog'));
}

export function changeCreateKind() {
  clearCreateErrors();
  updateCreateFields();
}

function clearCreateErrors() {
  clearDialogMessages('create');
  createAttachments.showError('');
}

function resetCreateForm() {
  byId('create-kind').value = 'awi';
  byId('create-content').value = '';
  createAttachments.reset();
  byId('create-target').value = '';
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
  const isChoice = isUwi && !showFormatHint && byId('create-question-type').value === 'choice';
  byId('awi-fields').hidden = !isAwi || showFormatHint;
  byId('uwi-fields').hidden = !isUwi || showFormatHint;
  byId('choice-fields').hidden = !isChoice;
  // 一括登録は各エントリのfrontmatterの値だけを用いるため、対象リポジトリ欄を隠す。
  byId('create-repo-fields').hidden = isBatch || showFormatHint;
  if (isBatch || showFormatHint) clearCreateTargetError();
  byId('create-content-label').textContent = isBatch || showFormatHint ? 'show形式テキスト' : '本文';
  if (!isChoice || choiceValues().length >= 2) {
    setFieldError(byId('create-choices'), byId('create-choices-error'), '');
  }
  createAttachments.setAccepting(acceptsAttachments());
  updateCreateBranchChoices();
}

export function clearCreateTargetError() {
  setFieldError(byId('create-target'), byId('create-target-error'), '');
}

// 入力した対象repositoryが系統を登録している場合だけ系統を選ぶ欄を出し、初期選択を`default_branch`の系統にする。
// 系統を登録していないrepositoryや対象repositoryが空の入力では、欄を出さず系統を送らない。
export function updateCreateBranchChoices() {
  const field = byId('create-branch-fields');
  const select = byId('create-branch');
  const repo = byId('create-target').value.trim();
  const settings = byId('create-repo-fields').hidden ? undefined : wiState.branchRegistry[repo];
  field.hidden = !settings;
  if (!settings) {
    select.replaceChildren();
    return;
  }
  const current = select.value;
  const unchanged = [...select.children].map(option => option.value).join('\n') === settings.branches.join('\n');
  if (!unchanged) {
    select.replaceChildren(...settings.branches.map(branch => {
      const option = document.createElement('option');
      option.value = branch;
      option.textContent = branch;
      return option;
    }));
  }
  select.value = unchanged && settings.branches.includes(current) ? current : settings.default_branch;
}

// サーバーの`is_show_batch_format`と同じく、先頭エントリより前に構造行（空行・種別見出し・target_repo見出し）だけを許す。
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
  clearDialogMessages('create');
  openDialog(byId('create-dialog'), origin || document.activeElement, byId('create-content'));
}

const IGNORED_SINGLE_FIELD_LABELS = {
  target_repo: 'target-repo',
  target_branch: '系統',
  scope: '確認範囲',
  question_type: '回答形式',
  choices: '選択肢',
  confirm_plan: '方針を確認してから進める',
};

function createResultMessage(isBatch, result) {
  const filenames = Array.isArray(result.filenames) ? result.filenames : [];
  const warnings = Array.isArray(result.warnings) ? result.warnings : [];
  const renamed = Object.entries(result.mapping || {}).filter(([original, saved]) => original !== saved);
  // 種別awi・uwiのまま送ったshow形式の本文をサーバーが一括登録として取り込んだ場合、応答の`batch`が真になる。
  const autoBatch = !isBatch && result.batch === true;
  const ignored = Array.isArray(result.ignored_fields) ? result.ignored_fields : [];
  const summary = isBatch || autoBatch
    ? (autoBatch ? 'show形式の本文のため一括登録として取り込みました。' : '') +
      `${filenames.length}件を取り込みました。` +
      (renamed.length ? `改名: ${renamed.map(([original, saved]) => `${original} -> ${saved}`).join('、')}` : '') +
      (ignored.length
        ? ` 使わなかった入力欄: ${ignored.map(name => IGNORED_SINGLE_FIELD_LABELS[name] || name).join('、')}`
        : '')
    : (filenames[0] ? `${filenames[0]}を追加しました。` : '項目を追加しました。');
  return warnings.length ? diagnostic('WI', SERVE_HOST, `${WI_ROOT} / 項目登録`, `${summary} 警告: ${warnings.join('、')}`) : summary;
}

export async function createEntry(event) {
  event.preventDefault();
  if (wiState.pendingOperations.has('create')) return;
  clearCreateErrors();
  const type = byId('create-kind').value;
  const isBatch = type === 'batch';
  // 一括登録は原文保持のため、送信値へtrimを適用せず入力の生テキストをそのまま送る。
  const rawContent = byId('create-content').value;
  const message = rawContent.trim();
  const targetRepo = byId('create-target').value.trim();
  clearCreateTargetError();
  const choices = choiceValues();
  // show形式の候補は単件用の選択肢検証を保留し、保存形式の確定と本文検証をサーバーへ渡す。
  const showFormatHint = isShowFormatCandidate(rawContent);
  setFieldError(
    byId('create-content'), byId('create-content-error'),
    message ? '' : (isBatch ? 'show形式テキストを入力してください。' : '本文を入力してください。')
  );
  const choiceInvalid = !showFormatHint && type === 'uwi' && byId('create-question-type').value === 'choice' && choices.length < 2;
  setFieldError(byId('create-choices'), byId('create-choices-error'), choiceInvalid ? '選択肢を2件以上入力してください。' : '');
  if (firstInvalid([byId('create-content'), byId('create-choices')])) return;
  if (!acceptsAttachments() && createAttachments.hasPending()) {
    createAttachments.showError('一括登録では添付を保存できません。添付を外してから追加してください。');
    return;
  }
  // 単件でも未trimの入力を添え、show形式の本文ならサーバーが原文のまま一括登録へ切り替える。
  const payload = isBatch ? {text: rawContent} : {type, messages: [message], raw_text: rawContent};
  if (!isBatch) {
    if (targetRepo) payload.target_repo = targetRepo;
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
  // 所要は追加ボタンから、ダイアログを閉じた後の一覧の再描画と結果の表示までを1件の操作として残す。
  const operation = beginOperation('wi', 'mutation:create', {trigger: 'click'});
  let outcome = 'ok';
  try {
    const result = await (runPending('create', {
      container: byId('create-form'), button: byId('create-submit-button')
    }, async () => api(isBatch ? '/api/entries/batch' : '/api/entries', {
      method: 'POST', body: JSON.stringify({...payload, ...await createAttachments.payload()}), timing: operation.timing
    })));
    closeDialog(byId('create-dialog'));
    await (clearFilters({timing: operation.timing}));
    const filenames = Array.isArray(result.filenames) ? result.filenames : [];
    const skipped = Array.isArray(result.skipped) ? result.skipped : [];
    deliverOperationMessage(createResultMessage(isBatch, result), false, [...filenames, ...Object.values(result.mapping || {}), ...skipped]);
  } catch (error) {
    if (error.payload?.code === 'sync_incomplete') {
      outcome = 'sync-incomplete';
      await clearFilters({timing: operation.timing});
      deliverOperationFailure(error);
      return;
    }
    outcome = 'error';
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
    deliverOperationFailure(error, {prefix: '項目を追加できませんでした。 '});
    if (byId('create-dialog').open) focusBelowAlert(byId('create-content'), byId('create-alert'));
  } finally {
    operation.end(outcome);
  }
}
