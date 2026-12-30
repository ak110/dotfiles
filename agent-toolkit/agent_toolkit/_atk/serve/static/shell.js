// 続けて押した2回目が、1回目で同じ位置に出た別のボタン（「採用」に重なる「採用を確定」など）へ届くと、確認を読まずに確定する。
// 1つずつ離す配置では、画面を足すたびに漏れるため、全部の画面で、別のボタンへ届いた2回目以降を捨てる。
// 1回目のボタンが描き直しで入れ替わった時だけは、同じ名前なら同じ操作とみなして通す。
// 指で続けて押した時は、ブラウザーがclickのdetailを増やさないことがあるため、押した間隔と位置で見分ける。 pyfltr: allow-comment(外部制約)
const REPEATED_TAP_MS = 500;
const REPEATED_TAP_PX = 24;
const pressName = control => control.getAttribute("aria-label") || control.textContent.trim();
let press = null;
let touching = false;
addEventListener("pointerdown", event => { touching = event.pointerType === "touch"; }, true);
for (const kind of ["mousedown", "click"]) {
  addEventListener(kind, event => {
    if (!event.isTrusted || event.detail === 0) return;
    const control = event.target.closest?.("button, a, summary") ?? event.target;
    const repeated = press !== null && (event.detail > 1 || touching && event.timeStamp - press.at < REPEATED_TAP_MS &&
      Math.hypot(event.clientX - press.x, event.clientY - press.y) < REPEATED_TAP_PX);
    const refused = repeated && control !== press.control && control.matches("button") &&
      (press.control.isConnected || pressName(control) !== press.name);
    if (refused) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
    if (kind !== "click") return;
    press = {...(refused ? press : {control, name: pressName(control)}), at: event.timeStamp, x: event.clientX, y: event.clientY};
  }, true);
}

const screens = new Map();

export function registerScreen(name, screen) {
  screens.set(name, screen);
}

function screenNameFromUrl(url) {
  const path = new URL(url, location.href).pathname.replace(/\/$/, "");
  if (path.endsWith("/wi-processing-lists") || path.endsWith("/plans")) return "plans";
  if (path.endsWith("/sessions")) return "sessions";
  if (path.endsWith("/process-loop")) return "process-loop";
  if (path.endsWith("/agents")) return "agents";
  if (path.endsWith("/usage")) return "usage";
  if (path.endsWith("/settings")) return "settings";
  return "wi";
}

const lastScreenUrls = new Map();
let currentUrl = location.href;
for (const method of ["pushState", "replaceState"]) {
  const native = history[method].bind(history);
  history[method] = (...args) => {
    native(...args);
    currentUrl = location.href;
  };
}

// 読んでいた位置を保つため、スクロールはしない。 pyfltr: allow-comment(判断の理由)
export function focusScreenContent(name) {
  const skip = document.getElementById(`screen-${name}`)?.querySelector("a.skip-content");
  if (skip) document.getElementById(skip.hash.slice(1))?.focus({preventScroll: true});
}

function showScreen(name, focusContent = false) {
  currentUrl = location.href;
  document.documentElement.dataset.screen = name;
  document.body.dataset.screen = name;
  const panel = document.getElementById(`screen-${name}`);
  document.title = `${panel.querySelector("h1").textContent} - atk serve`;
  for (const screen of document.querySelectorAll(".screen")) {
    screen.hidden = screen.id !== `screen-${name}`;
  }
  for (const picker of document.querySelectorAll(".app-nav-picker")) picker.value = name;
  for (const link of document.querySelectorAll("nav.app-nav a[href]")) {
    const current = screenNameFromUrl(link.href) === name;
    if (current) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (focusContent) focusScreenContent(name);
  document.dispatchEvent(new CustomEvent("atk-screen-change", {detail: name}));
}

function isSameOriginNavigation(link, event) {
  if (event.defaultPrevented) return false;
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false;
  if (link.target && link.target !== "_self") return false;
  return new URL(link.href, location.href).origin === location.origin;
}

document.addEventListener("click", (event) => {
  const skip = event.target.closest("a.skip-content");
  if (skip && isSameOriginNavigation(skip, event)) {
    event.preventDefault();
    document.getElementById(skip.hash.slice(1))?.focus();
    return;
  }
  const note = event.target.closest('.markdown-body a[href^="#"]');
  if (note && isSameOriginNavigation(note, event)) {
    // 既定の移動は履歴を足し、開いているダイアログを閉じる。 pyfltr: allow-comment(判断の理由)
    event.preventDefault();
    note.closest(".markdown-body").querySelector(`#${CSS.escape(note.hash.slice(1))}`)?.scrollIntoView();
    return;
  }
  const link = event.target.closest("nav.app-nav a[href], a[data-screen-link]");
  if (!link || !isSameOriginNavigation(link, event)) return;
  event.preventDefault();
  if (link.hasAttribute("data-screen-link")) openScreenTarget(link.href);
  else navigateTo(link.href);
});

function restoreTooltip(event) {
  event.target.closest?.("[data-tooltip-dismissed]")?.removeAttribute("data-tooltip-dismissed");
}
document.addEventListener("focusout", restoreTooltip);
document.addEventListener("pointerover", restoreTooltip);
document.addEventListener("keydown", event => {
  if (event.key !== "Escape") return;
  const tooltip = document.querySelector("[data-tooltip]:focus-visible, [data-tooltip]:hover");
  if (!tooltip || tooltip.hasAttribute("data-tooltip-dismissed")) return;
  tooltip.setAttribute("data-tooltip-dismissed", "");
});

function navigateTo(href) {
  const url = new URL(href, location.href);
  const name = screenNameFromUrl(url);
  if (name === document.body.dataset.screen) return;
  lastScreenUrls.set(document.body.dataset.screen, location.href);
  history.pushState({atkShell: true}, "", lastScreenUrls.get(name) ?? url);
  showScreen(name, true);
}

navigator.serviceWorker?.addEventListener("message", event => {
  if (event.data?.type !== "atk-open-notification-target") return;
  event.ports[0]?.postMessage({opened: openNotificationTarget(event.data.url)});
});

function openNotificationTarget(href) {
  let url;
  try {
    url = new URL(href, location.href);
  } catch {
    return false;
  }
  if (url.origin !== location.origin) return false;
  const name = screenNameFromUrl(url);
  document.dispatchEvent(new CustomEvent("atk-notification-target-will-open", {detail: name}));
  if (document.querySelector("dialog[open]")) return false;
  showScreenTarget(url, name);
  return true;
}

// 項目だけを指すURL（通知・ほかの画面からのリンク）で開いた時は、そのURLに一覧の条件がない。
// 使っていた条件を保ち、呼び出し元が条件の入ったURLへ書き直す。 pyfltr: allow-comment(判断の理由)
export function openedAsTarget() {
  return history.state?.atkTarget === true;
}

export function replaceUrl(url) {
  const state = {...history.state};
  delete state.atkTarget;
  history.replaceState(state, "", url);
}

export function writeSearch(input) {
  const url = new URL(location.href);
  const value = input.value.trim();
  if (value) url.searchParams.set("q", value);
  else url.searchParams.delete("q");
  replaceUrl(url);
}

export function restoreSearch(input) {
  if (openedAsTarget()) {
    writeSearch(input);
    return false;
  }
  const value = new URLSearchParams(location.search).get("q") ?? "";
  if (value === input.value.trim()) return false;
  input.value = value;
  return true;
}

function closeOpenDialogs() {
  for (const dialog of [...document.querySelectorAll("dialog[open]")].reverse()) {
    if (!dialog.open) continue;
    if (dialog.dispatchEvent(new Event("cancel", {cancelable: true}))) dialog.close();
    else if (dialog.open) return false;
  }
  return true;
}

export function openScreenTarget(href) {
  const url = new URL(href, location.href);
  const name = screenNameFromUrl(url);
  if (closeOpenDialogs()) showScreenTarget(url, name);
}

function showScreenTarget(url, name) {
  if (name !== document.body.dataset.screen) lastScreenUrls.set(document.body.dataset.screen, location.href);
  history.pushState({atkShell: true, atkTarget: true}, "", url.href);
  showScreen(name, true);
  window.dispatchEvent(new PopStateEvent("popstate", {state: history.state}));
}

window.addEventListener("popstate", event => {
  const {href} = location;
  const {state} = history;
  const previousUrl = currentUrl;
  const name = screenNameFromUrl(href);
  const hadDialog = document.querySelector("dialog[open]") !== null;
  const closed = closeOpenDialogs();
  if (location.href !== href) history.replaceState(state, "", href);
  if (!closed) {
    history.pushState({atkShell: true}, "", previousUrl);
    event.stopImmediatePropagation();
    return;
  }
  if (name !== document.body.dataset.screen) {
    // ダイアログは閉じたので、次にこの画面へ戻るURLから、開いていた項目を外す。 pyfltr: allow-comment(判断の理由)
    const left = new URL(previousUrl);
    left.searchParams.delete("filename");
    lastScreenUrls.set(document.body.dataset.screen, left.href);
  }
  showScreen(name, !hadDialog || name !== document.body.dataset.screen);
});

document.addEventListener("DOMContentLoaded", () => {
  const initialName = document.body.dataset.screen;
  for (const nav of document.querySelectorAll(".app-nav")) {
    const picker = document.createElement("select");
    picker.className = "app-nav-picker";
    picker.setAttribute("aria-label", "画面を切り替える");
    picker.autocomplete = "off";
    picker.dataset.viewOnly = "";
    const links = new Map();
    for (const link of nav.querySelectorAll("a[href]")) {
      const name = screenNameFromUrl(link.href);
      links.set(name, link.href);
      picker.append(new Option(link.textContent, name));
    }
    picker.addEventListener("change", () => {
      navigateTo(links.get(picker.value));
      picker.value = document.body.dataset.screen;
    });
    nav.append(picker);
  }
  for (const name of screens.keys()) {
    for (const area of document.querySelectorAll(`#screen-${name} [data-starting]`)) {
      area.inert = false;
      area.removeAttribute("data-starting");
    }
  }
  showScreen(initialName);
  void screens.get(initialName)?.init();
  for (const [name, screen] of screens) {
    if (name !== initialName) void screen.init();
  }
});
