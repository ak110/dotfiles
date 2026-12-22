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
let currentScreenUrl = location.href;

export function focusScreenContent(name) {
  const skip = document.getElementById(`screen-${name}`)?.querySelector("a.skip-content");
  if (skip) document.getElementById(skip.hash.slice(1))?.focus();
}

function showScreen(name, focusContent = false) {
  currentScreenUrl = location.href;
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
  const link = event.target.closest("nav.app-nav a[href]");
  if (!link || !isSameOriginNavigation(link, event)) return;
  event.preventDefault();
  navigateTo(link.href);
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
  event.preventDefault();
});

function navigateTo(href) {
  const url = new URL(href, location.href);
  const name = screenNameFromUrl(url);
  if (name === document.body.dataset.screen || !canSwitchScreen(name)) return;
  lastScreenUrls.set(document.body.dataset.screen, location.href);
  history.pushState({atkShell: true}, "", lastScreenUrls.get(name) ?? url);
  showScreen(name, true);
}

function canSwitchScreen(name) {
  return document.dispatchEvent(new CustomEvent("atk-screen-will-change", {detail: name, cancelable: true}));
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
  // 画面を切り替えても各画面の入力は文書に残るため、離脱の確認は出さずに切り替える。 pyfltr: allow-comment
  if (name !== document.body.dataset.screen) lastScreenUrls.set(document.body.dataset.screen, location.href);
  history.pushState({atkShell: true}, "", url.href);
  showScreen(name, true);
  // 各画面はURLから表示対象を復元する処理を戻る・進むの操作に登録しているため、同じ処理で対象を開く。 pyfltr: allow-comment
  window.dispatchEvent(new PopStateEvent("popstate", {state: history.state}));
  return true;
}

window.addEventListener("popstate", () => {
  const name = screenNameFromUrl(location.href);
  if (name !== document.body.dataset.screen && !canSwitchScreen(name)) {
    history.pushState({atkShell: true}, "", currentScreenUrl);
    return;
  }
  showScreen(name, true);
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
  showScreen(initialName);
  void screens.get(initialName)?.init();
  for (const [name, screen] of screens) {
    if (name !== initialName) void screen.init();
  }
});
