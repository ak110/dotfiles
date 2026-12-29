import {appIcon, placeNodes} from "./common.js";
import {usable} from "./focus_keeper.js";
import {focusScreenContent} from "./shell.js";
import {linkWiReferences} from "./wi_reference.js";

// 操作の結果の通知を出す・消す・閉じる・置く場所の決まりは、ここだけが持つ。
// 成功は`notifySuccess`で右下に出し、読み終わる頃に消す。開く必要があるリンクか警告を含む成功は、閉じるまで残す。
// 失敗と警告は`operation.js`の`writeResult`でやり直す操作のそばに出す。ワークアイテム一覧の失敗だけは右下に並べる。
// ダイアログを開いている間に届いた通知は、背景に隠れて押せなくならないよう、ダイアログの中に出す。
// pyfltr: allow-comment(判断の理由)
const SHORT_MS = 6000;
const SHORT_LENGTH = 40;
const READING_MS = 100;

const successes = [];
const awayFailures = new Map();
let listFailures = [];
const dialogs = [];
const areas = new Map();
const nodes = new WeakMap();
const counter = {};
let lastFocused = null;

const topDialog = () => dialogs.at(-1) ?? null;
// 確認の文とボタンを通知で動かしたり覆ったりしないよう、確認のダイアログには出さず、閉じるまでその下で待たせる。
// pyfltr: allow-comment(判断の理由)
const noticeLayer = () => dialogs.findLast(dialog => !dialog.hasAttribute("data-confirmation")) ?? null;
const shownScreen = () => document.body.dataset.screen;

// 本文にフォーカスがない時は、直前まで操作していた場所を戻り先にする。 pyfltr: allow-comment(判断の理由)
function currentFocus() {
  const active = document.activeElement;
  return active && active !== document.body && !active.closest(".ui-toast") ? active : lastFocused;
}

document.addEventListener("focusin", ({target}) => {
  if (target.closest(".ui-toast")) return;
  lastFocused = target;
  // クリックで押し始めたボタンを、指を離す前に動かすと押せない。 pyfltr: allow-comment(判断の理由)
  if (!target.matches("button:focus-visible")) return;
  const place = target.closest("[data-notice-area]");
  if (!place || place === target) return;
  const area = place.querySelector(":scope > .ui-toast:not([hidden], [data-vacated])");
  if (!area) return;
  // 下端が見えていても、通知の裏ならブラウザーはフォーカス先をスクロールしない。 pyfltr: allow-comment(判断の理由)
  const rect = target.getBoundingClientRect();
  const cover = area.getBoundingClientRect();
  if (rect.right <= cover.left || rect.bottom <= cover.top || rect.top >= cover.bottom) return;
  const gap = parseFloat(getComputedStyle(area).marginBlockEnd);
  place.scrollTop += Math.max(0, Math.min(rect.bottom - cover.top + gap, rect.top - place.getBoundingClientRect().top));
});

// 閉じると、×へ来る前か、通知が出た時に操作していた場所へフォーカスを戻す。 pyfltr: allow-comment(判断の理由)
// `close`は、続けて閉じる通知があれば、その×を返す。 pyfltr: allow-comment(判断の理由)
export function dismissButton(part, close, fallback = focusLayer) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `button-icon ${part}`;
  button.setAttribute("aria-label", "操作通知を閉じる");
  button.append(appIcon("x"));
  const origin = currentFocus();
  let previous = null;
  button.addEventListener("focus", ({relatedTarget}) => {
    if (relatedTarget && !relatedTarget.closest(".ui-toast")) previous = relatedTarget;
  });
  button.addEventListener("click", () => {
    const layer = button.closest("dialog");
    const worked = lastFocused;
    const next = close();
    // 閉じた時に画面の本文へ移したフォーカスは、使っていた場所に数えない。 pyfltr: allow-comment(判断の理由)
    lastFocused = worked;
    const reachable = node => node && usable(node) && node.closest("dialog") === layer;
    const target = [next, lastFocused, previous, origin].find(reachable);
    if (target) target.focus({preventScroll: true});
    else fallback(layer);
  });
  return button;
}

function focusLayer(dialog) {
  if (dialog) dialog.querySelector(".dialog-body").focus({preventScroll: true});
  else focusScreenContent(shownScreen());
}

const withName = (name, message) => name && !message.includes(name) ? `${name}: ${message}` : message;

function itemNode(item, {message, filenames = [], failed, close}) {
  const shown = nodes.get(item);
  if (shown?.message === message) return shown.node;
  const node = document.createElement("div");
  node.className = `ui-toast-item${failed ? "" : " ui-toast-result"}`;
  const text = document.createElement("span");
  text.className = "ui-toast-text";
  text.textContent = message;
  const names = filenames.filter(name => typeof name === "string" && name.endsWith(".md"));
  if (names.length) linkWiReferences(text, {referenced_wi_names: [...new Set(names)]}, {allowUnlistedDated: false});
  node.append(text, dismissButton("ui-toast-close", () => {
    const buttons = [...node.closest(".ui-toast").querySelectorAll(".ui-toast-close")];
    const index = buttons.indexOf(node.lastChild);
    close();
    return buttons[index + 1] ?? buttons[index - 1];
  }));
  nodes.set(item, {message, node});
  return node;
}

function countNode(message) {
  const shown = nodes.get(counter);
  if (shown?.message === message) return shown.node;
  const node = document.createElement("div");
  node.className = "ui-toast-item";
  node.textContent = message;
  nodes.set(counter, {message, node});
  return node;
}

function createArea(dialog) {
  const notice = document.createElement("div");
  notice.className = "operation-notice ui-toast";
  notice.hidden = true;
  notice.setAttribute("role", "status");
  notice.setAttribute("aria-atomic", "false");
  const list = document.createElement("div");
  list.className = "operation-notice-message ui-toast-message";
  if (!dialog) {
    notice.id = "operation-notice";
    list.id = "operation-notice-message";
  }
  notice.append(list);
  return notice;
}

function areaOf(dialog) {
  if (!areas.has(dialog)) areas.set(dialog, createArea(dialog));
  const area = areas.get(dialog);
  const screen = document.getElementById(`screen-${shownScreen()}`);
  const place = dialog ? dialog.querySelector(".ui-dialog-body") : screen.querySelector("[data-notice-area]") ?? screen;
  if (area.parentElement !== place) {
    clearArea(area);
    place.append(area);
  }
  area.toggleAttribute("data-floating", place === screen);
  return area;
}

function clearArea(area) {
  area.hidden = true;
  area.removeAttribute("data-over");
  area.firstChild.replaceChildren();
  releaseSpace(area);
}

function releaseSpace(area) {
  delete area.dataset.vacated;
  area.inert = false;
  area.removeAttribute("aria-hidden");
}

// 下端の通知の分だけ、読む内容の末尾は上にある。 pyfltr: allow-comment(判断の理由)
export function noticeHeight(place) {
  const area = place.querySelector(":scope > .ui-toast");
  return area && !area.hidden && !area.hasAttribute("data-over") ? area.offsetHeight + parseFloat(getComputedStyle(area).marginBlockEnd) : 0;
}

function scrollerOf(area) {
  const place = area.parentElement;
  return getComputedStyle(place).overflowY === "visible" ? place.closest("dialog") : place;
}

// 末尾まで送った位置で通知の場所をすぐに詰めると、読んでいる内容が動く。詰めても動かない位置へ送るまで、場所だけを残す。
// pyfltr: allow-comment(判断の理由)
function heldByScroll(area) {
  if (area.hidden || area.matches("[data-floating], [data-over]")) return false;
  const {scrollHeight, scrollTop, clientHeight} = scrollerOf(area);
  return scrollTop > 0 && scrollTop + clientHeight > scrollHeight - noticeHeight(area.parentElement) + 1;
}

document.addEventListener("scroll", () => {
  for (const area of areas.values()) if (area.hasAttribute("data-vacated") && !heldByScroll(area)) clearArea(area);
  if (![...awayFailures.keys()].some(isSeen)) return;
  settleAway();
  render();
}, {capture: true, passive: true});

function vacate(area) {
  if (area.hidden || area.hasAttribute("data-vacated")) return;
  if (!heldByScroll(area)) {
    clearArea(area);
    return;
  }
  area.dataset.vacated = "";
  area.inert = true;
  area.setAttribute("aria-hidden", "true");
}

function failuresIn(dialog) {
  const list = dialog ? [] : listFailures.filter(({away}) => away || shownScreen() === "wi");
  return [...[...awayFailures.values()].filter(item => item.dialog === dialog), ...list];
}

function renderArea(dialog) {
  const area = areaOf(dialog);
  const focused = area.contains(document.activeElement);
  const results = successes.filter(item => (item.lasting ? item.dialog : noticeLayer()) === dialog);
  const failures = failuresIn(dialog);
  if (!results.length && !failures.length) {
    vacate(area);
    if (focused) focusLayer(dialog);
    return;
  }
  const height = area.hidden || area.hasAttribute("data-vacated") ? 0 : area.offsetHeight;
  const list = area.firstChild;
  const shown = [
    ...results.map(({node}) => node),
    ...(failures.length > 1 ? [countNode(`失敗が${failures.length}件あります。`)] : []),
    ...failures.map(item => itemNode(item.owner ?? item, {...item, failed: true})),
  ];
  const first = list.firstChild;
  const addedFailure = failures.length ? shown.slice(results.length).find(node => node.parentElement !== list) : null;
  placeNodes(list, shown);
  if (first !== shown[0]) list.scrollTop = 0;
  if (failures.length) area.dataset.tone = "error";
  else delete area.dataset.tone;
  area.setAttribute("role", failures.length ? "alert" : "status");
  releaseSpace(area);
  // 中身がスクロールしないダイアログでは、通知の出入りで高さとボタンの位置が変わらないよう、中身に重ねる。
  // pyfltr: allow-comment(判断の理由)
  if (dialog && area.hidden) {
    const {scrollHeight, clientHeight} = scrollerOf(area);
    area.toggleAttribute("data-over", scrollHeight <= clientHeight);
  }
  area.hidden = false;
  // 残っている成功が長くても、届いた失敗から読めるようにする。 pyfltr: allow-comment(判断の理由)
  if (addedFailure && results.length) list.scrollTop += addedFailure.getBoundingClientRect().top - list.getBoundingClientRect().top;
  if (focused && !area.contains(document.activeElement)) focusLayer(dialog);
  if (settleCovered(dialog, area.offsetHeight > height)) renderArea(dialog);
}

function render() {
  for (const dialog of [null, ...dialogs]) renderArea(dialog);
}

function countDown(item) {
  stopCountDown(item);
  if (item.lasting || document.hidden || topDialog() !== noticeLayer() || item.node.contains(document.activeElement)) return;
  item.started = performance.now();
  item.timer = setTimeout(() => {
    dropSuccess(item);
    render();
  }, item.remaining);
}

function stopCountDown(item) {
  if (item.timer === null) return;
  clearTimeout(item.timer);
  item.timer = null;
  item.remaining = Math.max(0, item.remaining - (performance.now() - item.started));
}

function dropSuccess(item) {
  stopCountDown(item);
  const index = successes.indexOf(item);
  if (index >= 0) successes.splice(index, 1);
}

// `key`は操作の同一性を表し、同じ操作の前の成功と入れ替える。`name`は、文だけではどの操作の結果か分からない時に頭へ付ける。
// pyfltr: allow-comment(判断の理由)
// `warning`は、成功の文に続けて読ませる警告。 pyfltr: allow-comment(判断の理由)
export function notifySuccess({key, name = "", message, warning = "", filenames = []}) {
  followDialogs();
  clearSuccess(key);
  const text = withName(name, message) + warning;
  const item = {key, dialog: noticeLayer(), timer: null, remaining: SHORT_MS + Math.max(0, text.length - SHORT_LENGTH) * READING_MS};
  item.node = itemNode(item, {message: text, filenames, failed: false, close: () => {
    dropSuccess(item);
    render();
  }});
  item.lasting = Boolean(warning) || item.node.querySelector("a") !== null;
  item.node.addEventListener("focusin", () => stopCountDown(item));
  item.node.addEventListener("focusout", ({relatedTarget}) => {
    if (!item.node.contains(relatedTarget) && successes.includes(item)) countDown(item);
  });
  successes.unshift(item);
  render();
  countDown(item);
}

// やり直す前と対象を替えた時に、前の結果を消す。閉じるまで残す成功は消さない。 pyfltr: allow-comment(判断の理由)
export function clearSuccess(key) {
  for (const item of successes.filter(shown => shown.key === key && !shown.lasting)) dropSuccess(item);
  render();
}

// ワークアイテム一覧の失敗。`away`は、ほかの画面にいる間に届いたか。 pyfltr: allow-comment(判断の理由)
export function showListFailures(failures) {
  followDialogs();
  listFailures = failures;
  render();
}

const inView = ({isIntersecting, intersectionRatio, intersectionRect}) =>
  isIntersecting && (intersectionRatio >= 0.5 || intersectionRect.height >= innerHeight / 3);

// 失敗の欄が別の画面・タブ・閉じた項目の中か、送った先の外か、開いているダイアログか右下の通知の裏にある間は、右下にも操作名を添えて出す。
// 対象を替えて欄に出せない失敗は、画面に置いていない欄を渡すと、閉じるまで右下に出る。 pyfltr: allow-comment(判断の理由)
const nearFailures = new Map();
const placement = new IntersectionObserver(entries => {
  for (const entry of entries) {
    const failure = nearFailures.get(entry.target);
    if (failure) failure.inView = inView(entry);
  }
  followDialogs();
  settleAway();
  render();
}, {threshold: [0, 0.25, 0.5]});

// 右下の写しが自分の元の欄を隠して消えなくなるのを防ぐため、写しを除いた高さから始め、隠れると分かった写しの分だけ足す。
// pyfltr: allow-comment(判断の理由)
function coveredFailures(dialog) {
  const area = areas.get(dialog);
  const covered = new Set();
  if (!area || area.hidden || area.hasAttribute("data-vacated")) return covered;
  const list = area.firstChild;
  const cover = area.getBoundingClientRect();
  const near = [...nearFailures].filter(([output, {inView}]) => inView && output.closest("dialog") === dialog && output.checkVisibility())
    .map(([output]) => output);
  const blockSize = node => node?.parentElement === list ? node.offsetHeight + parseFloat(getComputedStyle(node).marginBlockStart) : 0;
  const sizes = new Map(near.map(output => [output, blockSize(nodes.get(awayFailures.get(output))?.node)]));
  const count = nodes.get(counter)?.node;
  const total = [...list.children].filter(node => node !== count).length;
  const failures = failuresIn(dialog).length;
  for (;;) {
    const left = near.filter(output => sizes.get(output) && !covered.has(output));
    if (left.length === total) return covered;
    const counted = failures - left.length > 1 ? 0 : blockSize(count);
    const rest = list.scrollHeight - counted - left.reduce((sum, output) => sum + sizes.get(output), 0);
    const top = cover.bottom - Math.min(rest, list.clientHeight);
    const added = near.filter(output => {
      const text = output.getBoundingClientRect();
      return !covered.has(output) && text.right > cover.left && text.bottom > top + 1 && text.top < cover.bottom;
    });
    if (!added.length) return covered;
    for (const output of added) covered.add(output);
  }
}

// 画面を替えた直後は`inView`が前の画面のままなので、描かれているかも見る。 pyfltr: allow-comment(判断の理由)
function isSeen(output) {
  const dialog = output.closest("dialog");
  return nearFailures.get(output).inView && output.checkVisibility() && dialog === topDialog() && !coveredFailures(dialog).has(output);
}

function showAway(output, failure, dialog) {
  awayFailures.set(output, {dialog, message: failure.message, close: () => {
    failure.closed = true;
    awayFailures.delete(output);
    render();
  }});
}

function settleAway() {
  for (const [output, failure] of nearFailures) {
    if (failure.inView === undefined) continue;
    if (isSeen(output)) awayFailures.delete(output);
    else if (!failure.told) showAway(output, failure, noticeLayer());
    failure.told = true;
  }
}

// 後から出た通知が、読めていた失敗を隠した時も右下に並べる。通知を避けて画面を送ると、入力中の欄が動く。
// 読み手が画面を送って裏に入れた時は並べない。 pyfltr: allow-comment(判断の理由)
function settleCovered(dialog, grown) {
  let changed = false;
  const covered = coveredFailures(dialog);
  for (const [output, failure] of nearFailures) {
    if (!failure.told || output.closest("dialog") !== dialog) continue;
    if (awayFailures.has(output)) {
      if (covered.has(output) || !isSeen(output)) continue;
      awayFailures.delete(output);
    } else {
      if (!grown || failure.closed || !covered.has(output)) continue;
      showAway(output, failure, dialog);
    }
    changed = true;
  }
  return changed;
}

export function followFailure(output, name, message) {
  placement.unobserve(output);
  nearFailures.delete(output);
  if (awayFailures.delete(output)) render();
  if (!message) return;
  const failure = {message: withName(name, message), inView: undefined, told: false};
  nearFailures.set(output, failure);
  // 作ったばかりの欄は、呼び出し元が画面へ置き終えてから見る。 pyfltr: allow-comment(判断の理由)
  queueMicrotask(() => {
    if (nearFailures.get(output) !== failure) return;
    if (output.isConnected) {
      placement.observe(output);
      return;
    }
    failure.inView = false;
    followDialogs();
    settleAway();
    render();
  });
}

const dialogChanges = new MutationObserver(() => followDialogs());
dialogChanges.observe(document, {subtree: true, attributeFilter: ["open"]});

function followDialogs() {
  dialogChanges.takeRecords();
  const opened = [...document.querySelectorAll("dialog[open]")];
  const closed = dialogs.filter(dialog => !opened.includes(dialog));
  const added = opened.filter(dialog => !dialogs.includes(dialog));
  if (!closed.length && !added.length) return;
  for (const dialog of closed) {
    dialogs.splice(dialogs.indexOf(dialog), 1);
    areas.get(dialog)?.remove();
    areas.delete(dialog);
  }
  dialogs.push(...added);
  for (const item of [...successes, ...awayFailures.values()]) if (closed.includes(item.dialog)) item.dialog = noticeLayer();
  settleAway();
  render();
  for (const item of successes) countDown(item);
}

document.addEventListener("atk-screen-change", () => render());
document.addEventListener("visibilitychange", () => {
  for (const item of successes) countDown(item);
});
