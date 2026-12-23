// WIの追加・編集とUWIの回答で、貼り付け・ドロップ・ファイル選択で受けた添付を、保存を押すまで画面だけに持つ。 pyfltr: allow-comment
import {
  ATTACHMENT_LIMITS, BASE_PATH, formatCliTime, markEdited
} from "./common.js";
import {
  byId
} from "./wi_state.js";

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

// サーバーの`validate_name`が受け付ける名前にする。英数字が残らない名前は日時から付ける。 pyfltr: allow-comment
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

// 添付を受け付けない場所へ落としたファイルをブラウザーが開くと、画面と入力を失う。 pyfltr: allow-comment
document.addEventListener('dragover', event => {
  if (!carriesFiles(event) || event.defaultPrevented) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = 'none';
});
document.addEventListener('drop', event => {
  if (carriesFiles(event)) event.preventDefault();
});

// `refusal`は添付を受け付けない理由を返す。受け付ける時は空文字列、画面の対象外の時は`null`を返す。 pyfltr: allow-comment
// `owned`は一覧へ出して外せる保存済みの添付の名前の集合を返す。省くと全部を出す。 pyfltr: allow-comment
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
  let restoring = null;
  let acceptingNow = true;
  let edited = () => {};

  function showError(message) {
    errorElement.textContent = message;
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
    row.className = 'attachment-row ui-tile';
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

  // 保存済みの添付を最新へ置き換え、残っている添付を外す指定は保つ。 pyfltr: allow-comment
  // 追加した添付は重なった名前だけを、ほかの追加した添付とも重ならない名前へ変え、元の名前からの対応を返す。 pyfltr: allow-comment
  function mergeSaved(entry) {
    const {own, rest} = split(entry);
    const latest = [...own, ...rest];
    const wasRemoved = item => removed.some(other => other.name === item.name && other.size === item.size);
    others = rest;
    saved = own.filter(item => !wasRemoved(item)).map(item => ({
      ...item, url: item.image ? attachmentUrl(entry.filename, item.name) : ''
    }));
    removed = own.filter(wasRemoved);
    const taken = new Set(latest.map(item => item.name.toLowerCase()));
    const used = [...latest, ...pending].map(item => item.name);
    const renames = new Map();
    for (const item of pending.filter(other => taken.has(other.name.toLowerCase()))) {
      const name = safeAttachmentName(item.name, used);
      renames.set(item.name, name);
      item.name = name;
      used.push(name);
    }
    return renames;
  }

  // 保存済みの添付と名前が重なって変えた添付を、本文の参照へも反映する。 pyfltr: allow-comment
  function mergeSavedReferences(entry) {
    const renames = mergeSaved(entry);
    const references = [...content.value.matchAll(REFERENCE)].filter(match => renames.has(match[1]));
    for (const {0: text, 1: name, index} of references.reverse()) {
      replaceText(`attachment:${renames.get(name)}`, index, index + text.length, 'preserve');
    }
    return renames.size > 0;
  }

  const lostMessage = items => `${items.map(item => item.name).join('、')}は残っていないため、戻せませんでした。もう一度添付してください。`;

  // 残した添付の中身を読む。読めない添付は外して、付け直しを求める。 pyfltr: allow-comment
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
      removed.push(item);
    }
    removeReference(item);
    markEdited(content);
    edited();
    showError('');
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
    showError(errors.join('\n'));
  }

  content.addEventListener('paste', event => {
    const images = pastedImages(event);
    // 表計算などは文字と一緒に画像も渡すため、文字があれば今までどおり文字を貼り付ける。 pyfltr: allow-comment
    if (!images.length || event.clipboardData.getData('text/plain')) return;
    event.preventDefault();
    add(images, {pasted: true});
  });
  // 送信中は本文欄が無効でフォーカスを失い、貼り付けは文書へ届く。 pyfltr: allow-comment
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
      restoring = null;
      this.load(entry);
    },
    // 最新の内容へ置き換えた本文に、添付の変更を入れ直す。 pyfltr: allow-comment
    load(entry) {
      mergeSaved(entry);
      removed.forEach(removeReference);
      insertMissingReferences(pending);
      showError('');
      render();
    },
    // 書きかけの添付を戻す。中身を読み終える前でも、名前と大きさを示す。 pyfltr: allow-comment
    restore(entry, {files = [], removed: names = []}, stored) {
      removed = split(entry).own.filter(item => names.includes(item.name));
      const items = files.map(item => ({...item, storedName: item.name, file: null, url: ''}));
      pending = items;
      const renamed = mergeSavedReferences(entry);
      showError('');
      render();
      restoring = items.length ? {items, lost: loadStored(items, stored)} : null;
      if (items.length) markEdited(content);
      if (renamed) edited();
    },
    onEdit(callback) { edited = callback; },
    draft: () => ({
      files: pending.map(({name, size, before, after}) => ({name, size, before, after})), removed: removed.map(item => item.name)
    }),
    async files() {
      await restoring?.lost;
      return pending.map(({name, file}) => ({name, file}));
    },
    // 一覧に残る添付を本文が参照しなければ、末尾へ入れ直す。 pyfltr: allow-comment
    restoreReferences() {
      insertMissingReferences([...saved, ...pending]);
    },
    // 他の担当が変えた保存済みの添付だけを、入力中の本文を保って取り込む。変わっていなければ`false`を返す。 pyfltr: allow-comment
    refresh(entry) {
      const key = items => JSON.stringify(items.map(item => [item.name, item.size]).sort());
      const {own, rest} = split(entry);
      if (key([...saved, ...removed]) === key(own) && key(others) === key(rest)) return false;
      if (mergeSavedReferences(entry)) edited();
      showError('');
      render();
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
    // `clear`は投稿ごと取り消す時に指定し、一覧の保存済みの添付も外す。 pyfltr: allow-comment
    async payload({clear = false} = {}) {
      const lost = await restoring?.lost ?? [];
      if (lost.length) throw new Error(lostMessage(lost));
      const dropped = clear ? [...saved, ...removed] : removed;
      const attachments = await Promise.all(pending.map(async item => ({name: item.name, data: await readBase64(item)})));
      return {
        ...(attachments.length ? {attachments} : {}),
        ...(dropped.length ? {removed_attachments: dropped.map(item => item.name)} : {})
      };
    },
    savedIn(entry) {
      const sizes = new Map((entry.attachments ?? []).map(item => [item.name, item.size]));
      return pending.every(item => sizes.get(item.name) === item.size) && removed.every(item => !sizes.has(item.name));
    },
    showError
  };
}
