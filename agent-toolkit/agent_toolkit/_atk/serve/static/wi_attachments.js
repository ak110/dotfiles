import {
  ATTACHMENT_LIMITS, BASE_PATH, formatCliTime, markEdited
} from "./common.js";
import {
  byId, wiState
} from "./wi_state.js";
import {isUnanswered} from "./write_request.js";

const PREVIEW_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);
const HISTORY_ATTACHMENT = 'history.md';
const RESERVED_STEM = /^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])$/i;

export function attachmentUrl(filename, name) {
  return `${BASE_PATH}/api/wi-attachments/${encodeURIComponent(filename)}/${encodeURIComponent(name)}`;
}

function sizeText(bytes) {
  const mib = bytes / 1024 / 1024;
  return mib >= 0.1 ? `${Math.ceil(mib * 10) / 10}MB` : `${Math.ceil(bytes / 1024)}KB`;
}

function timestampText(now) {
  return formatCliTime(now).slice(0, 19).replaceAll(/[-:]/g, '').replace('T', '-');
}

export function safeAttachmentName(original, usedNames, now = new Date()) {
  const dot = original.lastIndexOf('.');
  const extension = dot > 0 ? original.slice(dot + 1).replace(/[^A-Za-z0-9]/g, '').slice(0, 20) : '';
  let stem = (dot > 0 ? original.slice(0, dot) : original)
    .replace(/[^A-Za-z0-9_.-]+/g, '-').replace(/^[^A-Za-z0-9]+|[^A-Za-z0-9_]+$/g, '').slice(0, 90);
  if (!stem) stem = `file-${timestampText(now)}`;
  if (RESERVED_STEM.test(stem.split('.')[0])) stem = `file-${stem}`;
  const suffix = extension ? `.${extension}` : '';
  const used = new Set([HISTORY_ATTACHMENT, ...usedNames].map(name => name.toLowerCase()));
  let name = stem + suffix;
  for (let number = 2; used.has(name.toLowerCase()); number += 1) name = `${stem}-${number}${suffix}`;
  return name;
}

function pastedImageName(type, now = new Date()) {
  const extension = {'image/jpeg': 'jpg', 'image/svg+xml': 'svg'}[type] || type.slice('image/'.length);
  return `image-${timestampText(now)}.${extension}`;
}

export const REFERENCE = /(?<![A-Za-z0-9_.-])attachment:([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?)/g;

function referencePattern(name) {
  return new RegExp(`(?<![A-Za-z0-9_.-])attachment:${name.replaceAll('.', '\\.')}(?!\\.*[A-Za-z0-9_-])`);
}

function readBase64(item) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(',')[1] ?? '');
    reader.onerror = () => reject(new Error(`${item.name}を読み取れません。この添付を外し、ファイルを選び直してください。`));
    reader.readAsDataURL(item.file);
  });
}

function carriesFiles(event) {
  return Boolean(event.dataTransfer?.types.includes('Files'));
}

function pastedImages(event) {
  return [...(event.clipboardData?.files ?? [])].filter(file => file.type.startsWith('image/'));
}

document.addEventListener('dragover', event => {
  if (!carriesFiles(event) || event.defaultPrevented) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = 'none';
});
document.addEventListener('drop', event => {
  if (carriesFiles(event)) event.preventDefault();
});

export function createAttachmentInput({prefix, dropZone, refusal, contentId = `${prefix}-content`, owned = null}) {
  const content = byId(contentId);
  const list = byId(`${prefix}-attachment-list`);
  const picker = byId(`${prefix}-attachment-input`);
  const button = byId(`${prefix}-attachment-button`);
  const errorElement = byId(`${prefix}-attachment-error`);
  let pending = [];
  let saved = [];
  let others = [];
  let removed = [];
  let conflicts = [];
  let conflictClear = false;
  let reviewed = false;
  let restoring = null;
  let acceptingNow = true;
  let edited = () => {};

  function showError(message) {
    if (errorElement.textContent !== message) errorElement.textContent = message;
    errorElement.hidden = !message;
    if (message) errorElement.scrollIntoView({block: 'nearest', behavior: 'instant'});
  }

  function render() {
    const shown = [...saved.filter(item => item.name.toLowerCase() !== HISTORY_ATTACHMENT), ...pending];
    list.replaceChildren(...shown.map(attachmentRow));
    list.hidden = shown.length === 0;
  }

  function attachmentRow(item) {
    const row = document.createElement('li');
    row.className = 'attachment-row list-row ui-table-row ui-cluster';
    if (item.url) {
      const image = document.createElement('img');
      image.className = 'attachment-preview';
      image.src = item.url;
      image.alt = '';
      row.append(image);
    }
    const label = document.createElement('span');
    label.className = 'attachment-label';
    const name = document.createElement('span');
    name.className = 'attachment-name';
    name.textContent = item.name;
    const size = document.createElement('span');
    size.className = 'secondary-text';
    size.textContent = sizeText(item.size);
    label.append(name, size);
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'button-secondary';
    remove.textContent = '外す';
    remove.setAttribute('aria-label', `${item.name}を外す`);
    remove.addEventListener('click', () => removeItem(item));
    row.append(label, remove);
    return row;
  }

  function replaceText(text, start, end, mode) {
    content.setRangeText(text, start, end, mode);
    content.dispatchEvent(new Event('input', {bubbles: true}));
  }

  function removeReference({name, before = '', after = ''}) {
    const match = referencePattern(name).exec(content.value);
    if (!match) return;
    let start = match.index;
    let end = start + match[0].length;
    if (before && content.value.slice(0, start).endsWith(before)) start -= before.length;
    if (after && content.value.startsWith(after, end)) end += after.length;
    replaceText('', start, end, 'preserve');
  }

  function split(entry) {
    const all = entry?.attachments ?? [];
    const names = owned?.(entry);
    return {own: all.filter(item => !names || names.has(item.name)), rest: all.filter(item => names && !names.has(item.name))};
  }

  const clearing = () => owned && !content.value.trim() && !pending.length;
  const hashes = items => Object.fromEntries(items.map(({name, sha256}) => [name, sha256 ?? null]));

  function draft(files = pending, removals = removed) {
    const expected = hashes(clearing() ? [...saved, ...removals] : removals);
    for (const name of conflicts) expected[name] = null;
    return {
      files: files.map(({name, size, before, after}) => ({name, size, before, after})),
      removed: removals.map(item => item.name),
      hashes: expected
    };
  }

  function conflictMessage() {
    if (!conflicts.length) return '';
    return `${conflicts.join('、')}が元と同じか確認できず、添付を残しました。` +
      (clearing() ? '回答を取り消すには「外す」を押してください。' : '最新の添付を外すには「外す」を押してください。') +
      (reviewed ? '残す場合はもう一度送信してください。' : '');
  }

  function syncAnswerConflict() {
    if (!owned || !conflicts.length || conflictClear === clearing()) return;
    conflictClear = clearing();
    reviewed = false;
    showError(conflictMessage());
  }

  content.addEventListener('input', syncAnswerConflict);

  function mergeSaved(entry, {latestBody = false, previous = draft()} = {}) {
    const {own, rest} = split(entry);
    const latest = [...own, ...rest];
    const expected = previous.hashes ?? {};
    const clear = clearing();
    const names = new Set(previous.removed);
    const matches = item => item.sha256 && expected[item.name] === item.sha256;
    const wasRemoved = item => names.has(item.name) && matches(item);
    conflicts = own.filter(item => (names.has(item.name) || clear || expected[item.name] === null) && !matches(item))
      .map(item => item.name);
    conflictClear = clear;
    reviewed = false;
    others = rest;
    saved = own.filter(item => !wasRemoved(item)).map(item => ({
      ...item, url: item.image ? attachmentUrl(entry.filename, item.name) : ''
    }));
    const unanswered = !latestBody && isUnanswered(entry?.filename);
    const keepRemoved = unanswered && (!owned || wiState.editingPostId);
    removed = [...own.filter(wasRemoved), ...(keepRemoved ? removed.filter(item => !nameTaken(item, own)) : [])];
    const used = [...latest, ...pending].map(item => item.name);
    const renames = new Map();
    // 結果を確かめていない保存では、同じ名前の添付が、その保存で入ったものでありうる。 pyfltr: allow-comment(判断の理由)
    const renamed = unanswered ? [] : pending.filter(item => nameTaken(item, latest));
    for (const item of renamed) {
      const name = safeAttachmentName(item.name, used);
      renames.set(item.name, name);
      item.name = name;
      used.push(name);
    }
    if (latestBody) {
      removed.forEach(removeReference);
      insertMissingReferences(pending);
    } else if (renames.size) {
      renameReferences(renames);
    }
    if (renames.size) edited();
  }

  const nameTaken = (item, others) => others.some(({name}) => name.toLowerCase() === item.name.toLowerCase());

  function renameReferences(renames) {
    const references = [...content.value.matchAll(REFERENCE)].filter(match => renames.has(match[1]));
    for (const {0: text, 1: name, index} of references.reverse()) {
      replaceText(`attachment:${renames.get(name)}`, index, index + text.length, 'preserve');
    }
  }

  const lostMessage = items => `${items.map(item => item.name).join('、')}は残っていないため、戻せませんでした。もう一度添付してください。`;

  async function loadStored(items, stored) {
    const files = new Map((await stored).map(({name, file}) => [name, file]));
    const lost = [];
    for (const item of items) {
      item.file = files.get(item.storedName) ?? null;
      if (!item.file) lost.push(item);
      else if (pending.includes(item) && PREVIEW_TYPES.has(item.file.type)) item.url = URL.createObjectURL(item.file);
    }
    const shown = lost.filter(item => pending.includes(item));
    pending = pending.filter(item => !lost.includes(item));
    if (shown.length) {
      shown.forEach(removeReference);
      edited();
      showError(lostMessage(shown));
    }
    if (restoring?.items === items) restoring = null;
    render();
    return lost;
  }

  function removeItem(item) {
    const index = [...list.children].findIndex(row => row.contains(document.activeElement));
    if (pending.includes(item)) {
      if (item.url) URL.revokeObjectURL(item.url);
      pending = pending.filter(other => other !== item);
    } else {
      saved = saved.filter(other => other !== item);
      conflicts = conflicts.filter(name => name !== item.name);
      removed.push(item);
    }
    removeReference(item);
    syncAnswerConflict();
    markEdited(content);
    edited();
    showError(conflictMessage());
    render();
    const buttons = list.querySelectorAll('button');
    (buttons[Math.min(index, buttons.length - 1)] ?? button).focus();
  }

  function insertReferences(items, start, end) {
    const value = content.value;
    items.forEach((item, index) => {
      item.before = index ? '\n' : start > 0 && !/\s/.test(value[start - 1]) ? ' ' : '';
      item.after = index === items.length - 1 && end < value.length && !/\s/.test(value[end]) ? ' ' : '';
    });
    replaceText(items.map(item => `${item.before}attachment:${item.name}${item.after}`).join(''), start, end, 'end');
  }

  function add(files, {pasted = false} = {}) {
    const reason = refusal();
    if (reason === null) return;
    if (content.disabled) {
      showError('保存中のため添付していません。保存が終わってから添付し直してください。');
      return;
    }
    if (reason) {
      showError(reason);
      return;
    }
    const errors = [];
    const added = [];
    let total = [...saved, ...others, ...pending].reduce((sum, item) => sum + item.size, 0);
    for (const file of files) {
      if (file.size > ATTACHMENT_LIMITS.file) {
        errors.push(`${file.name}（${sizeText(file.size)}）は1ファイルの上限${sizeText(ATTACHMENT_LIMITS.file)}を超えるため、添付していません。` +
          '小さくするか分割して添付し直してください。');
        continue;
      }
      if (total + file.size > ATTACHMENT_LIMITS.item) {
        errors.push(`${file.name}（${sizeText(file.size)}）を加えると1件の合計の上限${sizeText(ATTACHMENT_LIMITS.item)}を超えるため、添付していません。` +
          'ほかの添付を外すか、小さくして添付し直してください。');
        continue;
      }
      total += file.size;
      const used = [...saved, ...others, ...removed, ...pending, ...added].map(item => item.name);
      added.push({
        name: safeAttachmentName(pasted ? pastedImageName(file.type) : file.name, used),
        size: file.size,
        file,
        url: PREVIEW_TYPES.has(file.type) ? URL.createObjectURL(file) : ''
      });
    }
    if (added.length) {
      insertReferences(added, pasted ? content.selectionStart : content.selectionEnd, content.selectionEnd);
      pending.push(...added);
      markEdited(content);
      edited();
      render();
    }
    showError(errors.join('\n') || conflictMessage());
  }

  content.addEventListener('paste', event => {
    const images = pastedImages(event);
    // 表計算などは文字と一緒に画像も渡すため、文字があれば今までどおり文字を貼り付ける。
    // pyfltr: allow-comment(外部制約)
    if (!images.length || event.clipboardData.getData('text/plain')) return;
    event.preventDefault();
    add(images, {pasted: true});
  });
  document.addEventListener('paste', event => {
    if (dropZone.open && content.disabled && pastedImages(event).length) add([]);
  });
  const acceptsDrop = event => refusal() !== null && carriesFiles(event);
  dropZone.addEventListener('dragover', event => {
    if (!acceptsDrop(event)) return;
    event.preventDefault();
    dropZone.dataset.dropping = 'true';
  });
  dropZone.addEventListener('dragleave', event => {
    if (!dropZone.contains(event.relatedTarget)) delete dropZone.dataset.dropping;
  });
  dropZone.addEventListener('drop', event => {
    delete dropZone.dataset.dropping;
    if (!acceptsDrop(event)) return;
    event.preventDefault();
    const folder = [...event.dataTransfer.items].map(item => item.webkitGetAsEntry?.()).find(entry => entry?.isDirectory);
    if (folder) {
      showError(`${folder.name}はフォルダーのため添付できません。中のファイルを添付してください。`);
      return;
    }
    add(event.dataTransfer.files);
  });
  button.addEventListener('click', () => picker.click());
  picker.addEventListener('change', () => {
    add(picker.files);
    picker.value = '';
  });

  function insertMissingReferences(items) {
    const missing = items.filter(item => !referencePattern(item.name).test(content.value));
    if (missing.length) insertReferences(missing, content.value.length, content.value.length);
  }

  return {
    reset(entry = null) {
      for (const item of pending) if (item.url) URL.revokeObjectURL(item.url);
      pending = [];
      removed = [];
      conflicts = [];
      restoring = null;
      this.load(entry);
    },
    load(entry) {
      mergeSaved(entry, {latestBody: true});
      render();
      showError(conflictMessage());
    },
    restore(entry, previous, stored) {
      const {files = [], removed: names = [], hashes: expected = {}} = previous;
      removed = names.map(name => ({name, sha256: expected[name]}));
      const items = files.map(item => ({...item, storedName: item.name, file: null, url: ''}));
      pending = items;
      restoring = items.length ? {items, lost: loadStored(items, stored)} : null;
      mergeSaved(entry, {previous});
      render();
      showError(conflictMessage());
      if (items.length) markEdited(content);
    },
    onEdit(callback) { edited = callback; },
    draft,
    pendingAfterSave() {
      const added = [...pending];
      const sent = new Set([...pending, ...removed]);
      const later = item => !sent.has(item);
      return () => draft(pending.filter(later), [...removed.filter(later), ...added.filter(item => !pending.includes(item))]);
    },
    async files() {
      await restoring?.lost;
      return pending.map(({name, file}) => ({name, file}));
    },
    reviewAnswer(clear) {
      if (!conflicts.length || reviewed && !clear) return false;
      reviewed = !clear;
      showError(conflictMessage());
      return true;
    },
    restoreReferences() {
      insertMissingReferences([...saved, ...pending]);
    },
    refresh(entry) {
      const key = items => JSON.stringify(items.map(item => [item.name, item.sha256]).sort());
      const {own, rest} = split(entry);
      const clashes = pending.some(item => nameTaken(item, [...own, ...rest]));
      if (!clashes && key([...saved, ...removed]) === key(own) && key(others) === key(rest)) return false;
      mergeSaved(entry);
      render();
      showError(conflictMessage());
      return true;
    },
    setAccepting(accepting) {
      button.hidden = !accepting;
      if (accepting !== acceptingNow) showError('');
      acceptingNow = accepting;
      byId(`${prefix}-attachments`).hidden = !accepting && pending.length === 0;
    },
    changed: () => pending.length > 0 || removed.length > 0,
    hasPending: () => pending.length > 0,
    async payload({clear = false} = {}) {
      const dropped = hashes(clear ? [...saved, ...removed] : removed);
      const additions = pending.map(item => ({item, name: item.name}));
      if (owned && conflicts.length && (clear || !reviewed)) throw new Error(conflictMessage());
      const lost = await restoring?.lost ?? [];
      if (lost.length) throw new Error(lostMessage(lost));
      const attachments = await Promise.all(additions.map(async ({item, name}) => ({name, data: await readBase64(item)})));
      return {
        ...(attachments.length ? {attachments} : {}),
        ...(Object.keys(dropped).length ? {removed_attachments: dropped} : {})
      };
    },
    showError
  };
}

export function maskedNotice(result) {
  const names = Array.isArray(result?.masked_attachments) ? result.masked_attachments : [];
  return names.length ? `秘匿値を伏せて保存した添付: ${names.join('、')}` : '';
}

export function maskedSentNotice(entry, payload) {
  const sent = new Set((payload.attachments ?? []).map(item => item.name));
  const masked = (entry.attachments ?? []).filter(item => item.masked === true && sent.has(item.name));
  return maskedNotice({masked_attachments: masked.map(item => item.name)});
}
