// WIの追加・編集で、貼り付け・ドロップ・ファイル選択で受けた添付を、保存を押すまで画面だけに持つ。 pyfltr: allow-comment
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

// `refusal`は添付を受け付けない理由を返す。受け付ける時は空文字列、画面の対象外の時は`null`を返す。 pyfltr: allow-comment
export function createAttachmentInput({prefix, dropZone, refusal}) {
  const content = byId(`${prefix}-content`);
  const list = byId(`${prefix}-attachment-list`);
  const picker = byId(`${prefix}-attachment-input`);
  const button = byId(`${prefix}-attachment-button`);
  const errorElement = byId(`${prefix}-attachment-error`);
  let filename = '';
  let pending = [];
  let saved = [];
  let removed = [];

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
    row.className = 'attachment-row';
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

  function removeItem(item) {
    const index = [...list.children].findIndex(row => row.contains(document.activeElement));
    if (item.file) {
      if (item.url) URL.revokeObjectURL(item.url);
      pending = pending.filter(other => other !== item);
    } else {
      saved = saved.filter(other => other !== item);
      removed.push(item);
    }
    const match = referencePattern(item.name).exec(content.value);
    if (match) {
      const {before = '', after = ''} = item;
      let start = match.index;
      let end = start + match[0].length;
      if (before && content.value.slice(0, start).endsWith(before)) start -= before.length;
      if (after && content.value.startsWith(after, end)) end += after.length;
      replaceText('', start, end, 'preserve');
    }
    markEdited(content);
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
    if (reason === null || content.disabled) return;
    if (reason) {
      showError(reason);
      return;
    }
    const errors = [];
    const added = [];
    let total = [...saved, ...pending].reduce((sum, item) => sum + item.size, 0);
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
      const used = [...saved, ...removed, ...pending, ...added].map(item => item.name);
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
      render();
    }
    showError(errors.join('\n'));
  }

  content.addEventListener('paste', event => {
    const images = [...(event.clipboardData?.files ?? [])].filter(file => file.type.startsWith('image/'));
    // 表計算などは文字と一緒に画像も渡すため、文字があれば今までどおり文字を貼り付ける。 pyfltr: allow-comment
    if (!images.length || event.clipboardData.getData('text/plain')) return;
    event.preventDefault();
    add(images, {pasted: true});
  });
  const carriesFiles = event => refusal() !== null && Boolean(event.dataTransfer?.types.includes('Files'));
  dropZone.addEventListener('dragover', event => {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    dropZone.dataset.dropping = 'true';
  });
  dropZone.addEventListener('dragleave', event => {
    if (!dropZone.contains(event.relatedTarget)) delete dropZone.dataset.dropping;
  });
  dropZone.addEventListener('drop', event => {
    delete dropZone.dataset.dropping;
    if (!carriesFiles(event)) return;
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

  return {
    reset(entry = null) {
      for (const item of pending) if (item.url) URL.revokeObjectURL(item.url);
      pending = [];
      this.load(entry);
    },
    // 選んだ添付を残したまま、保存済みの添付を最新の内容へ置き換え、本文に無い参照を末尾へ入れ直す。 pyfltr: allow-comment
    load(entry) {
      filename = entry?.filename ?? '';
      saved = (entry?.attachments ?? []).map(item => ({...item, url: item.image ? attachmentUrl(filename, item.name) : ''}));
      removed = [];
      const used = [];
      for (const item of pending) {
        item.name = safeAttachmentName(item.name, [...saved.map(other => other.name), ...used]);
        used.push(item.name);
      }
      const missing = pending.filter(item => !referencePattern(item.name).test(content.value));
      if (missing.length) insertReferences(missing, content.value.length, content.value.length);
      showError('');
      render();
    },
    setAccepting(accepting) {
      button.hidden = !accepting;
      showError('');
      byId(`${prefix}-attachments`).hidden = !accepting && pending.length === 0;
    },
    changed: () => pending.length > 0 || removed.length > 0,
    hasPending: () => pending.length > 0,
    async payload() {
      const attachments = await Promise.all(pending.map(async item => ({name: item.name, data: await readBase64(item)})));
      return {
        ...(attachments.length ? {attachments} : {}),
        ...(removed.length ? {removed_attachments: removed.map(item => item.name)} : {})
      };
    },
    savedIn(entry) {
      const sizes = new Map((entry.attachments ?? []).map(item => [item.name, item.size]));
      return pending.every(item => sizes.get(item.name) === item.size) && removed.every(item => !sizes.has(item.name));
    },
    showError
  };
}
