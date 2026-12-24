// 全画面は同じ文書に常駐し、各画面が登録する処理は初期化処理`init`だけとする。
const screens = new Map();

// 画面の初期化処理を登録する。画面のモジュールは文書の解析後、`DOMContentLoaded`より前に評価されるため、
// 登録した全画面の`init`を`DOMContentLoaded`で実行する。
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
// 戻る・進むを断る時に戻す、表示中のURL。各画面が選択をURLへ残す時も、`history`を通じて追う。 pyfltr: allow-comment
let currentUrl = location.href;
for (const method of ["pushState", "replaceState"]) {
  const native = history[method].bind(history);
  history[method] = (...args) => {
    native(...args);
    currentUrl = location.href;
  };
}

// 画面の本文へ操作位置を移す。読んでいた位置を保つため、スクロールはしない。 pyfltr: allow-comment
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
  if (link.hasAttribute("download")) return false;
  return new URL(link.href, location.href).origin === location.origin;
}

document.addEventListener("click", (event) => {
  const skip = event.target.closest("a.skip-content");
  if (skip && isSameOriginNavigation(skip, event)) {
    event.preventDefault();
    document.getElementById(skip.hash.slice(1))?.focus();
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
  // ダイアログを閉じる・検索を消す動きも同じ1回で行わせるため、既定の動作は止めない。 pyfltr: allow-comment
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

// 各画面は閲覧だけのダイアログを閉じる。入力や操作の途中のダイアログが残れば通知の対象を開かずに断り、サービスワーカーが新しいウィンドウで開く。 pyfltr: allow-comment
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

// 開いているダイアログを上から順に、Escapeと同じ処理で閉じる。送信中などで閉じなければfalseを返す。 pyfltr: allow-comment
function closeOpenDialogs() {
  for (const dialog of [...document.querySelectorAll("dialog[open]")].reverse()) {
    if (!dialog.open) continue;
    if (dialog.dispatchEvent(new Event("cancel", {cancelable: true}))) dialog.close();
    else if (dialog.open) return false;
  }
  return true;
}

// 特定の対象（会話・WIなど）を指すURLを、文書を読み直さずに開く。 pyfltr: allow-comment
export function openScreenTarget(href) {
  const url = new URL(href, location.href);
  const name = screenNameFromUrl(url);
  if (closeOpenDialogs()) showScreenTarget(url, name);
}

function showScreenTarget(url, name) {
  if (name !== document.body.dataset.screen) lastScreenUrls.set(document.body.dataset.screen, location.href);
  history.pushState({atkShell: true}, "", url.href);
  showScreen(name, true);
  // 各画面はURLから表示対象を復元する処理を戻る・進むの操作に登録しているため、同じ処理で対象を開く。 pyfltr: allow-comment
  window.dispatchEvent(new PopStateEvent("popstate", {state: history.state}));
}

// 各画面の処理より先に登録し、断った時は移動先の対象を開かせない。 pyfltr: allow-comment
window.addEventListener("popstate", event => {
  const {href} = location;
  const {state} = history;
  const previousUrl = currentUrl;
  const name = screenNameFromUrl(href);
  const hadDialog = document.querySelector("dialog[open]") !== null;
  const closed = closeOpenDialogs();
  // 閉じる処理は今のURLから対象を外すことがあるため、移動先のURLへ戻す。 pyfltr: allow-comment
  if (location.href !== href) history.replaceState(state, "", href);
  if (!closed) {
    history.pushState({atkShell: true}, "", previousUrl);
    event.stopImmediatePropagation();
    return;
  }
  // 同じ画面でダイアログを閉じた時は、閉じる処理が戻したフォーカスを保つ。 pyfltr: allow-comment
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
  // 読み込めなかった画面は、押しても動かない操作を押せる見た目にしない。 pyfltr: allow-comment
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
