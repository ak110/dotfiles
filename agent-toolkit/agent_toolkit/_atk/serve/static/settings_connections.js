import {BASE_PATH, formatDisplayTime, keepEqualNodes, setBusy} from "./common.js";
import {settleAnswer, writeRequest} from "./write_request.js";
import {button, createRowSummary, element} from "./settings_parts.js";
import {holdFocus} from "./focus_keeper.js";
import {localhostUrl} from "./passkey.js";

const ENTRA_KEYS = ["entra_tenant_id", "entra_client_id", "entra_certificate_file"];

function describeGlatasks(info) {
  if (!info.url) {
    return {summary: "未設定", text: "未設定（glatasks_url を設定して保存してください）", label: "GLATasksと連携", unset: true, removable: info.connected};
  }
  if (info.connected && info.url_matches) {
    return {summary: "連携済み", text: `連携済み（${info.auth_url}）`, label: "再連携する", removable: true};
  }
  if (info.connected) {
    return {
      summary: "要再連携", text: `別のURL（${info.auth_url}）で連携済みです。現在のURLで再連携してください。`,
      label: "GLATasksと連携", removable: true,
    };
  }
  return {summary: "未連携", text: "未連携", label: "GLATasksと連携"};
}

function describeEntra(info) {
  // Entra IDは、localhost以外のHTTPのURLを登録させない。 pyfltr: allow-comment(外部制約)
  const registrable = location.protocol === "https:" || location.hostname === "localhost";
  const link = registrable ? "" : localhostUrl();
  const reopen = registrable ? "" :
    `\n今のURLはアプリの戻り先に登録できません。ログイン${info.saved ? "し直す" : "する"}には、${link ? "次のURL" : "localhostかHTTPSのURL"}で開き直してください。`;
  const common = {link, unset: !registrable || !info.configured, removable: info.saved};
  if (info.connected) {
    const {last} = info;
    return {
      ...common, summary: last?.error ? "送受信に失敗" : "ログイン中", label: "ログインし直す",
      text: (last?.error ? `${info.address}の送受信に失敗しました（${formatDisplayTime(last.at * 1000)}）。自動でやり直します。\n${last.error}` :
        `${info.address}で送受信しています${last ? `（前回: ${formatDisplayTime(last.at * 1000)}）` : ""}。`) + reopen,
    };
  }
  const redirect = reopen || `\nアプリに登録する戻り先のURL: ${info.redirect_uri}`;
  if (!info.configured) {
    return {...common, summary: "未設定", text: `未設定（${ENTRA_KEYS.join("・")}を保存してください）${redirect}`, label: "ログイン"};
  }
  if (info.saved) {
    return {
      ...common, summary: "要再ログイン", label: "ログインし直す",
      text: `ログインの期限が切れたか、IDの設定が変わりました。ログインし直してください。${redirect}`,
    };
  }
  return {...common, summary: "未ログイン", text: `未ログイン${redirect}`, label: "ログイン"};
}

const CONNECTIONS = [
  {
    id: "glatasks", title: "GLATasks OAuth連携", search: "glatasks oauth 連携 認証 トークン glatasks_url glatasks_list_name",
    keys: ["glatasks_url"], after: "glatasks_list_name", describe: describeGlatasks,
    state: "連携状態", start: "連携を始められ", remove: "連携を解除", removed: "GLATasksとの連携を解除しました。", removing: "連携を解除でき",
  },
  {
    id: "entra", title: "Entra ID連携", search: `メール mail outlook microsoft 365 microsoft entra oauth ログイン 確認事項 回答 ${ENTRA_KEYS.join(" ")}`,
    keys: ENTRA_KEYS, after: "entra_certificate_file", describe: describeEntra,
    state: "ログインの状態", start: "ログインを始められ", remove: "ログアウト", removed: "ログアウトしました。", removing: "ログアウトでき",
  },
];

function createConnectionCard(connection, {settings, settingsFailing}) {
  const api = `${BASE_PATH}/api/${connection.id}`;
  let busy = false;
  let read = null;
  let unset = true;

  const card = element("details", "", "settings-row ui-disclosure-row");
  card.id = `settings-${connection.id}-oauth`;
  card.dataset.search = connection.search;
  const {summary, current} = createRowSummary(connection.title);
  const body = element("div", "", "settings-row-body ui-disclosure-row-body");
  const status = element("div", "", "ui-stack secondary-text");
  status.dataset.density = "compact";
  status.id = `settings-${connection.id}-status`;
  const message = element("p", "", "ui-notice");
  message.id = `settings-${connection.id}-message`;
  message.setAttribute("role", "status");
  message.hidden = true;
  const connectButton = button("", connect, "button-primary");
  const disconnectButton = button(connection.remove, disconnect, "button-secondary");
  const retryButton = button("再取得", retry, "button-secondary");
  const actions = element("div", "", "form-actions");
  actions.append(connectButton, disconnectButton, retryButton);
  body.append(status, message, actions);
  card.append(summary, body);
  connectButton.disabled = true;
  disconnectButton.hidden = true;
  retryButton.hidden = true;
  connectButton.textContent = connection.describe({}).label;
  showReading();

  function showStatus(text, link = "") {
    const lines = text.split("\n").map(line => element("p", line));
    if (link) {
      const anchor = element("a", link);
      anchor.href = link;
      lines.push(anchor);
    }
    keepEqualNodes(status, lines);
  }

  function showReading() {
    current.textContent = "確認中…";
    showStatus(`${connection.state}を確認中…`);
    retryButton.hidden = true;
  }

  function showMessage(text, kind) {
    message.hidden = !text;
    if (kind) message.dataset.tone = kind;
    else delete message.dataset.tone;
    message.setAttribute("role", kind === "error" ? "alert" : "status");
    message.textContent = text;
    if (text && document.activeElement?.matches("button")) message.scrollIntoView({block: "nearest"});
  }

  function press(pressed) {
    busy = pressed !== null;
    for (const control of [connectButton, disconnectButton, retryButton]) {
      setBusy(control, control === pressed);
      control.disabled = busy ? control !== pressed : control === connectButton && unset;
    }
  }

  const holdCardFocus = () => holdFocus(card, {fallback: () => summary});

  async function connect() {
    if (busy) return;
    press(connectButton);
    showMessage("", "");
    const {state, payload, message: failure} = await settleAnswer(writeRequest(`${api}/oauth/start`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({}),
    }), {action: connection.start, check: "「atk serve」が動いているか確かめて、もう一度押してください。"});
    if (state === "done") {
      window.location.assign(payload.authorize_url);
      return;
    }
    showMessage(failure, "error");
    press(null);
  }

  async function disconnect() {
    if (busy) return;
    const restoreFocus = holdCardFocus();
    press(disconnectButton);
    showMessage("", "");
    const {state, message: failure} = await settleAnswer(
      writeRequest(`${api}/oauth/disconnect`, {method: "POST"}),
      {action: connection.removing, check: `上に出る今の${connection.state}を確かめて、残っていればもう一度押してください。`},
    );
    if (state === "done") showMessage(connection.removed, "success");
    else showMessage(failure, "error");
    press(null);
    await refresh();
    restoreFocus();
  }

  async function retry() {
    if (busy) return;
    const restoreFocus = holdCardFocus();
    press(retryButton);
    await refresh();
    press(null);
    restoreFocus();
  }

  const settingsKey = () => JSON.stringify(connection.keys.map(key => settings()[key]?.effective));

  async function refresh() {
    const own = read = {key: settingsKey()};
    let response;
    try {
      response = await fetch(`${api}/status`, {cache: "no-store"});
      if (!response.ok) throw new Error();
      const info = await response.json();
      if (read !== own) return;
      const shown = connection.describe(info);
      retryButton.hidden = true;
      if (info.connected && message.dataset.tone === "success") showMessage("", "");
      current.textContent = shown.summary;
      showStatus(shown.text, shown.link);
      connectButton.textContent = shown.label;
      disconnectButton.hidden = !shown.removable;
      unset = Boolean(shown.unset);
      if (!busy) connectButton.disabled = unset;
    } catch {
      if (read !== own) return;
      read = null;
      if (!response || settingsFailing()) {
        if (!retryButton.hidden) showReading();
        return;
      }
      current.textContent = "取得失敗";
      showStatus(`${connection.state}を取得できませんでした。「再取得」を押してください。`);
      retryButton.hidden = false;
    }
  }

  function sync({fresh = false} = {}) {
    if (fresh) read = null;
    if (!card.isConnected || document.hidden || document.body.dataset.screen !== "settings") return;
    if (read?.key === settingsKey()) return;
    void refresh();
  }

  return {card, sync};
}

export function createConnectionCards({rowOf, settings, settingsFailing}) {
  const cards = CONNECTIONS.map(connection => ({connection, ...createConnectionCard(connection, {settings, settingsFailing})}));
  const sync = options => cards.forEach(({sync: syncCard}) => syncCard(options));
  return {
    render() {
      for (const {connection, card} of cards) if (!card.isConnected) rowOf(connection.after)?.after(card);
      sync();
    },
    sync,
  };
}
