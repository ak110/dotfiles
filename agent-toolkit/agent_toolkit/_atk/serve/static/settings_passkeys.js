import {BASE_PATH, SIGNED_IN_PASSKEY, formatDisplayTime, setBusy} from "./common.js";
import {confirmAction} from "./confirm_dialog.js";
import {deletePasskey, localhostUrl, registerPasskey, signOut, unusableReason} from "./passkey.js";
import {button, createRowSummary, element, hostLabel, nextFieldId} from "./settings_parts.js";

const date = seconds => formatDisplayTime(seconds == null ? null : new Date(seconds * 1000), {unknown: "未使用"});
const describe = item => `${item.name}（登録: ${date(item.created_at)}、${item.rp_id}）`;

// 有効にする前に、ログインできるようになるパスキーを端末ごとに見せて確かめる。 pyfltr: allow-comment
export async function confirmPasskeys(rows, data) {
  const enabling = rows.filter(row => row.item.key === "serve_auth" && row.payload().value === "true")
    .map(row => [row.host, data(row.host)?.serve_passkeys?.items ?? []]).filter(([, items]) => items.length);
  if (!enabling.length) return true;
  const text = enabling.map(([host, items]) => `${hostLabel(host)}:\n${items.map(item => `・${describe(item)}`).join("\n")}`);
  return confirmAction({
    title: "serve_authを有効にする確認",
    text: `次のパスキーを持つ人だけが画面を使えるようになります。覚えのないものがあれば、先に削除してください。\n\n${text.join("\n\n")}`,
    action: "有効にする",
  });
}

// 設定画面の「atk serve」分類に置く、パスキーの登録・一覧・削除とログアウト。 pyfltr: allow-comment
export function createPasskeyCard({getState, data, actions}) {
  const card = element("details", "", "settings-row ui-disclosure-row");
  card.dataset.passkeys = "";
  card.dataset.search = "パスキー passkey ログイン ログアウト 認証 serve_auth";
  const {summary, current} = createRowSummary("パスキー");
  const body = element("div", "", "settings-row-body ui-disclosure-row-body");
  const lists = element("div", "", "ui-stack");
  const removed = element("p", "", "settings-row-result");
  removed.setAttribute("role", "status");
  const form = element("form", "", "settings-item-form");
  const rows = element("div", "", "settings-host-rows ui-field-grid");
  const field = element("div", "", "settings-host-row");
  const input = element("input");
  input.id = `settings-field-${nextFieldId()}`;
  input.maxLength = 60;
  input.required = true;
  input.autocomplete = "off";
  input.placeholder = "例: 自宅のノートPC";
  const label = element("label", "新しいパスキーの名前");
  label.htmlFor = input.id;
  const value = element("div", "", "settings-host-value ui-cluster");
  value.append(input);
  field.append(label, value);
  rows.append(field);
  const outcome = element("p", "", "settings-item-result");
  outcome.setAttribute("role", "status");
  const submit = element("button", "パスキーを登録", "button-primary");
  submit.type = "submit";
  const logout = button("ログアウト", () => void run(logout, async () => {
    await signOut(BASE_PATH);
    location.reload();
  }), "button-secondary settings-form-start form-actions-start");
  logout.hidden = !SIGNED_IN_PASSKEY;
  const footer = element("div", "", "form-actions settings-form-actions");
  footer.append(logout, outcome, submit);
  const guide = element("p", "", "ui-notice");
  guide.dataset.tone = "warning";
  form.append(rows, footer);
  body.append(removed, lists, guide, form);
  card.append(summary, body);
  let busy = false;
  let failure = null;

  const reason = unusableReason();
  guide.hidden = !reason;
  if (reason) {
    const local = localhostUrl();
    guide.append(reason);
    if (local) {
      const link = element("a", local);
      link.href = local;
      guide.append("登録するには、次のURLで開き直してください: ", link);
    } else guide.append("登録するには、localhostかHTTPSのホスト名のURLで開き直してください。");
    rows.hidden = true;
    submit.hidden = true;
    form.hidden = !SIGNED_IN_PASSKEY;
  }

  // 操作が終わったら空文字列、断られたら理由を返す。 pyfltr: allow-comment
  async function attempt(control, action) {
    busy = true;
    setBusy(control, true);
    removed.textContent = "";
    failure = null;
    try {
      await action();
      return "";
    } catch (error) {
      return error.message;
    } finally {
      await actions.reload();
      busy = false;
      setBusy(control, false);
    }
  }

  async function run(control, action, done = "") {
    if (busy) return;
    outcome.setAttribute("role", "status");
    outcome.textContent = "";
    const error = await attempt(control, action);
    outcome.setAttribute("role", error ? "alert" : "status");
    outcome.classList.toggle("settings-long-result", Boolean(error));
    outcome.textContent = error || done;
    if (error) footer.scrollIntoView({block: "nearest"});
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    void run(submit, async () => {
      await registerPasskey(BASE_PATH, input.value);
      input.value = "";
      // 登録が無いためにserve_authを有効にできなかった案内は、登録で解消する。 pyfltr: allow-comment
      for (const stale of card.previousElementSibling.querySelectorAll('[role="alert"]')) stale.textContent = "";
    }, "登録しました。");
  });

  async function remove(item, control) {
    if (busy) return;
    if (!await confirmAction({title: "パスキーの削除の確認", text: `${describe(item)}を削除しますか？このパスキーでログインしているブラウザーもログアウトします。`,
      action: "パスキーを削除", danger: true})) return;
    const error = await attempt(control, () => deletePasskey(BASE_PATH, item.id));
    if (error) failure = {id: item.id, error};
    else removed.textContent = `${item.name}を削除しました。`;
    draw();
    if (!error) {
      summary.focus();
      return;
    }
    const line = lists.querySelector("[data-delete-failed]");
    line?.querySelector("button").focus();
    line?.scrollIntoView({block: "nearest"});
  }

  function hostList(host, {items, error}) {
    const section = element("section", "", "ui-stack");
    section.dataset.density = "compact";
    section.dataset.passkeyHost = host;
    section.append(element("h4", hostLabel(host), "section-heading"));
    if (error) section.append(element("p", error, "settings-host-error"));
    else if (!items.length) section.append(element("p", "登録はありません", "secondary-text"));
    const list = element("ul", "", "ui-list");
    for (const item of items) {
      const line = element("li", "", "ui-row ui-split");
      line.dataset.keepLine = "";
      const text = element("div");
      const facts = element("div", "", "ui-cluster secondary-text");
      facts.append(...[`登録: ${date(item.created_at)}`, `最終使用: ${date(item.last_used_at)}`, `ホスト名: ${item.rp_id}`,
        ...(item.id === SIGNED_IN_PASSKEY && !host ? ["ログイン中"] : [])].map(fact => element("span", fact)));
      text.append(element("strong", item.name), facts);
      line.append(text);
      if (!host) {
        const control = button("削除", () => void remove(item, control), "button-danger");
        control.setAttribute("aria-label", `${item.name}を削除`);
        line.append(control);
      }
      if (!host && failure?.id === item.id) {
        line.dataset.deleteFailed = "";
        const reason = element("p", failure.error, "settings-host-error");
        reason.setAttribute("role", "alert");
        text.append(reason);
      }
      list.append(line);
    }
    if (items.length) section.append(list);
    return section;
  }

  let shown = "";
  function render(after) {
    if (after.nextElementSibling !== card) after.after(card);
    draw();
  }

  function draw() {
    const hosts = getState().names.filter(host => data(host)?.serve_passkeys).map(host => [host, data(host).serve_passkeys]);
    const signature = JSON.stringify([hosts, failure]);
    if (signature === shown) return;
    shown = signature;
    current.textContent = hosts.filter(([, found]) => found.error || found.items.length).map(([host, found]) =>
      `${hosts.length > 1 ? `${hostLabel(host)}: ` : ""}${found.error ? "読めません" : `${found.items.length}件`}`).join("\n");
    lists.replaceChildren(...hosts.map(([host, found]) => hostList(host, found)));
    if (hosts.length > 1) {
      lists.append(element("p", "別のホストのパスキーの登録と削除は、そのホストのatk serveで行います。", "secondary-text"));
    }
  }

  return {render};
}
