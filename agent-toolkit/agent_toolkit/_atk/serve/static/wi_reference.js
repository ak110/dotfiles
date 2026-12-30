import {readFailure} from "./common.js";
import {bindCopyButton} from "./copy_button.js";
import {openScreenTarget} from "./shell.js";
import {BASE_PATH, appIcon, observeUpdateStatusDialog, recoverRead, setDisplayedReadError, setUpdateError} from "./common.js";

const DATED = String.raw`\d{8}-\d{6}-\d{3,}\.md`;

const childDialogs = [];
let referenceSequence = 0;
let renderDetailView, openMainDetail, readEntry;
let legacyNames;
let legacyRequest;

export function entryPageUrl(entry) {
  const query = new URLSearchParams({filename: entry.filename});
  return `${BASE_PATH}/?${query.toString()}`;
}

export function configureWiReferences(render, open, read) {
  renderDetailView = render;
  openMainDetail = open;
  readEntry = read;
}

export function decorateWiReferences(container, {beforeLink, filename, wrapText} = {}) {
  for (const reference of container.querySelectorAll("[data-wi-reference]")) {
    if (reference.dataset.wiReference !== filename) reference.replaceWith(wiLink(reference.dataset.wiReference));
  }
  const text = container.textContent;
  if (!text.includes(".md")) return;
  const prepare = beforeLink && (() => {
    beforeLink?.();
    beforeLink = undefined;
  });
  const decorate = names => linkWiReferences(container,
    {filename, referenced_wi_names: names}, {beforeLink: prepare, wrapText});
  decorate(legacyNames);
  if (legacyNames || !text.replace(new RegExp(DATED, "g"), "").includes(".md")) return;
  legacyRequest ??= recoverRead(document.body.dataset.screen, BASE_PATH + "/api/wi-reference-names").then(async response => {
    if (!response.ok) throw new Error(String(response.status));
    const result = await response.json();
    return Array.isArray(result.names) ? result.names.filter(name => typeof name === "string") : [];
  }).then(names => (legacyNames = names)).catch(() => []).finally(() => { legacyRequest = undefined; });
  void legacyRequest.then(names => {
    if (container.isConnected && container.textContent === text && names.length) decorate(names);
  });
}

export function wiLink(filename) {
  const link = document.createElement('a');
  link.href = entryPageUrl({filename});
  link.textContent = filename;
  link.dataset.wiReferenceName = filename;
  link.addEventListener('click', event => {
    if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    void openReferencedWi(filename, link);
  });
  link.addEventListener("auxclick", event => {
    if (event.button !== 1) return;
    event.preventDefault();
    window.open(link.href, "_blank", "noopener");
  });
  return link;
}

export function linkWiReferences(container, entry, {beforeLink, allowUnlistedDated = true, wrapText} = {}) {
  const knownNames = (entry.referenced_wi_names ?? []).slice().sort((a, b) => b.length - a.length);
  const alternatives = knownNames.map(name => name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  if (allowUnlistedDated) alternatives.push(DATED);
  if (!alternatives.length) return;
  const filenames = new RegExp(
    String.raw`(?<![A-Za-z0-9_.-])(?:${alternatives.join('|')})(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])`, 'gu'
  );
  if (!filenames.test(container.textContent)) return;
  filenames.lastIndex = 0;
  const surroundingLink = beforeLink ? container.closest('a') : null;
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, {
    acceptNode: node => {
      const link = node.parentElement.closest('a');
      return link && link !== surroundingLink ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
    },
  });
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const fragment = document.createDocumentFragment();
    let end = 0;
    for (const match of node.data.matchAll(filenames)) {
      const filename = match[0];
      if (filename === entry.filename) continue;
      const prefix = node.data.slice(end, match.index);
      const link = wiLink(filename);
      if (prefix) fragment.append(referenceText(prefix, wrapText));
      if (wrapText) {
        link.setAttribute('aria-label', filename);
        link.replaceChildren(wrapText(filename));
      }
      if (container.classList.contains("summary-cell")) {
        const slot = document.createElement("span");
        slot.dataset.reference = filename;
        slot.append(link);
        fragment.append(slot);
      } else fragment.append(link);
      end = match.index + filename.length;
    }
    if (!end) continue;
    const suffix = node.data.slice(end);
    if (suffix) fragment.append(referenceText(suffix, wrapText));
    beforeLink?.();
    beforeLink = undefined;
    const parent = node.parentElement;
    const previousText = wrapText && parent.dataset.wiReferenceText === '' ? parent : node;
    previousText.replaceWith(fragment);
  }
}

function referenceText(value, wrapText) {
  if (!wrapText) return value;
  const element = wrapText(value);
  element.dataset.wiReferenceText = '';
  return element;
}

function closeReferencedWi() {
  const dialog = childDialogs.pop();
  if (dialog) {
    dialog.close();
    dialog.remove();
  }
}

export function closeWiReferences() {
  while (childDialogs.length) closeReferencedWi();
}

function referenceDialog(origin, returnSelector) {
  const parent = origin.closest('dialog');
  const parentFilename = parent?.querySelector('.detail-filename')?.textContent;
  const dialog = document.createElement('dialog');
  observeUpdateStatusDialog(dialog);
  dialog.className = 'ui-dialog detail-dialog wi-reference-dialog';
  dialog.dataset.size = 'reading';
  const title = document.createElement('h2');
  title.id = `wi-reference-title-${childDialogs.length + 1}`;
  dialog.setAttribute('aria-labelledby', title.id);
  const header = document.createElement('header');
  header.className = 'dialog-header ui-dialog-header';
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'dialog-close button-icon ui-dialog-close';
  close.autofocus = true;
  close.setAttribute('aria-label', '閉じる');
  close.append(appIcon('x'));
  close.addEventListener('click', closeReferencedWi);
  header.append(title, close);
  const body = document.createElement('div');
  body.className = 'dialog-body ui-dialog-body';
  body.tabIndex = 0;
  const loading = document.createElement('span');
  loading.className = 'inline-loading';
  loading.setAttribute('role', 'status');
  const loadingLabel = document.createElement('span');
  loadingLabel.className = 'visually-hidden';
  loadingLabel.textContent = '読み込み中';
  loading.append(loadingLabel);
  body.append(loading);
  const footer = document.createElement('footer');
  footer.className = 'dialog-footer ui-dialog-footer';
  const frame = document.createElement('article');
  frame.className = 'dialog-frame wi-dialog-frame';
  frame.append(header, body, footer);
  dialog.append(frame);
  const screen = document.body.dataset.screen;
  dialog.addEventListener('close', () => {
    const index = childDialogs.indexOf(dialog);
    if (index !== -1) childDialogs.splice(index, 1);
    dialog.remove();
    if (!origin.isConnected) {
      const scope = parent ?? document.getElementById(`screen-${document.body.dataset.screen}`);
      const sameParentEntry = parent?.querySelector('.detail-filename')?.textContent === parentFilename;
      const replacement = sameParentEntry
        ? scope?.querySelector(returnSelector)
        : null;
      if (replacement) replacement.focus({preventScroll: true});
      else if (parent?.open) parent.querySelector('.dialog-body')?.focus();
    }
  });
  if (parent) parent.after(dialog);
  else {
    let layer = document.querySelector(".wi-reference-layer");
    if (!layer) {
      layer = document.createElement("div");
      layer.className = "wi-reference-layer";
      document.body.append(layer);
    }
    layer.append(dialog);
  }
  if (parent) dialog.dataset.depth = String(Math.min(6, Number(parent.dataset.depth ?? 0) + 1));
  childDialogs.push(dialog);
  return {dialog, screen, header, title, close, body, loading, footer};
}

export async function openTextAttachment(origin) {
  const {dialog, screen, title, body, footer} = referenceDialog(origin, `a[href="${CSS.escape(origin.getAttribute('href'))}"]`);
  title.className = 'page-heading';
  title.textContent = origin.textContent;
  const download = origin.cloneNode(false);
  download.removeAttribute('aria-haspopup');
  download.className = 'button-secondary';
  download.textContent = 'ダウンロード';
  footer.append(download);
  const controller = new AbortController();
  dialog.addEventListener('close', () => controller.abort());
  dialog.showModal();
  const current = () => dialog.open && document.body.dataset.screen === screen;
  const markdown = /\.md$/i.test(origin.textContent);
  let response;
  try {
    response = await recoverRead(screen, origin.href + (markdown ? '?view=html' : ''), {prompt: true, urgent: true, signal: controller.signal});
    if (!response.ok) throw new Error(String(response.status));
    const text = await response.text();
    if (!current()) return;
    const content = document.createElement('div');
    if (markdown && text) {
      content.className = 'entry-content markdown-body';
      content.dataset.density = 'compact';
      content.innerHTML = text;
      decorateWiReferences(content);
    } else {
      content.className = 'attachment-text';
      content.textContent = text || '空のファイルです。';
    }
    body.replaceChildren(content);
  } catch {
    if (!current()) return;
    const failure = document.createElement('p');
    failure.className = 'ui-notice';
    failure.dataset.tone = 'error';
    failure.setAttribute('role', 'alert');
    const reason = response && !response.ok ? readFailure(response.status, response.headers.get('X-Atk-Read-Failure')) : 'temporary';
    failure.textContent = reason === 'missing' ? '添付が見つかりません。' :
      reason === 'temporary' ? '読み込み失敗。開き直してください。' : '添付を読み込めません。';
    body.replaceChildren(failure);
  }
}

async function openReferencedWi(filename, origin) {
  const selector = `[data-wi-reference-name="${CSS.escape(filename)}"]`;
  const {dialog, screen, header, title, close, body, loading, footer} = referenceDialog(origin, selector);
  header.dataset.stackNarrow = '';
  const titleFilename = document.createElement('span');
  const titleState = document.createElement('span');
  title.append(titleFilename, ' ', titleState);
  titleFilename.className = 'detail-filename';
  titleFilename.textContent = filename;
  titleState.className = 'status-chip state-badge';
  title.className = 'page-heading ui-cluster';
  const copy = document.createElement('button');
  copy.type = 'button';
  copy.className = 'button-secondary button-icon';
  copy.setAttribute('aria-label', 'ファイル名をコピー');
  copy.dataset.tooltip = 'ファイル名をコピー';
  const actions = document.createElement('div');
  actions.className = 'ui-actions';
  actions.append(copy);
  close.before(actions);
  const copyStatus = document.createElement('p');
  copyStatus.className = 'visually-hidden';
  copyStatus.setAttribute('role', 'status');
  const copyFailure = document.createElement('p');
  copyFailure.className = 'ui-notice';
  copyFailure.dataset.tone = 'error';
  copyFailure.dataset.pinned = '';
  copyFailure.setAttribute('role', 'alert');
  copyFailure.hidden = true;
  let content = document.createElement('div');
  content.append(loading);
  body.replaceChildren(copyStatus, copyFailure, content);
  const open = document.createElement('button');
  open.type = 'button';
  open.textContent = 'このWIを開く';
  open.className = 'button-primary';
  open.inert = true;
  footer.append(open);
  const key = `reference:${++referenceSequence}`;
  bindCopyButton(copy, {
    key, label: () => filename, read: () => filename, status: copyStatus,
    fail: message => {
      copyFailure.hidden = !message;
      copyFailure.textContent = message;
    }
  });
  dialog.addEventListener('close', () => setUpdateError(screen, key));
  dialog.showModal();
  async function read() {
    if (!dialog.open) return;
    try {
      const {entry} = await readEntry(filename);
      if (!dialog.open || document.body.dataset.screen !== screen) return;
      setUpdateError(screen, key);
      const view = document.getElementById('detail-view-template').content.cloneNode(true);
      const parts = new Map();
      for (const part of view.querySelectorAll('[id]')) {
        parts.set(part.id, part);
        part.removeAttribute('id');
      }
      parts.get('detail-metadata').dataset.layout = 'inline-items';
      parts.set('detail-filename', titleFilename);
      parts.set('detail-state', titleState);
      content.replaceWith(view);
      content = parts.get("detail-view");
      renderDetailView(entry, id => parts.get(id));
      open.inert = false;
      open.addEventListener('click', () => {
        if (document.body.dataset.screen === 'wi') openMainDetail(entry);
        else openScreenTarget(entryPageUrl({filename}));
      });
    } catch (error) {
      if (!dialog.open || document.body.dataset.screen !== screen) return;
      if (readFailure(error.status) !== "temporary") {
        setUpdateError(screen, key);
        content.textContent = error.status === 404 ? 'WIが見つかりません。' : error.message;
      } else {
        setDisplayedReadError(screen, key, 'WIの参照を取得できません。', read, {shown: false});
      }
    }
  }
  await read();
}
