import {orderedRepositories, repositoryShortName, saveRepositoryOrder} from "./common.js";
import {confirmAction} from "./confirm_dialog.js";
import {bindFormDraft} from "./drafts.js";
import {button, changesRepositoryField, control, createRow, element, hostLabel, joinList, place, rowDirty, setValue, nextFieldId} from "./settings_parts.js";

// pyfltr: allow-comment 項目名は`atk config repos list`の出力のキーにそろえ、画面だけの和訳にしない。
const REPOSITORY_SHARED = [
  ["edit", ["allow", "awi", "deny"]],
  ["platforms"],
  ["branches"],
  ["default_branch"],
  ["merge_from"],
  ["short_name"],
];
const REPOSITORY_HOST_FIELDS = ["path", "process_loop"];

// 公開担当を変える時だけ、保存の前に変更先を示して確かめる。取り消したら何も保存しない。 pyfltr: allow-comment
export async function confirmPublisher(rows) {
  const change = rows.find(row => row.publisherChange)?.publisherChange();
  return !change || confirmAction({
    title: "公開担当の変更の確認", text: `${change.repo} の公開担当を ${change.target} に変更しますか？`, action: "保存",
  });
}

// pyfltr: allow-comment 設定画面の「リポジトリ」分類の行を作り、保存した設定と各ホストの値へ合わせる。
export function createRepositorySection({sections, repositories, data, ready, getState, newRecord, reconcileInputs, actions}) {
  function repositoryValues(attributes = {}) {
    return [
      attributes.edit ?? "deny",
      (attributes.platforms ?? ["linux", "windows"]).join(","),
      (attributes.branches ?? []).join(","),
      attributes.default_branch ?? "",
      Object.entries(attributes.merge_from ?? {}).map(([target, source]) => `${target}=${source}`).join(","),
      attributes.short_name ?? "",
    ];
  }

  function repositoryHostValues(attributes) {
    return [attributes?.path ?? "", String(attributes?.process_loop ?? false)];
  }

  function move(repo, offset) {
    const order = repositoryNames();
    const from = order.indexOf(repo);
    const to = from + offset;
    if (from < 0 || to < 0 || to >= order.length) return;
    order.splice(to, 0, ...order.splice(from, 1));
    const record = repositories.get(repo);
    try {
      saveRepositoryOrder(order);
    } catch {
      record.outcome.textContent = "表示順を保存できません。ブラウザーのサイトデータの設定を確認してください。";
      return;
    }
    reconcileRepositories();
    const control = offset < 0 ? record.up : record.down;
    (control.disabled ? record.summary : control).focus();
    record.summary.scrollIntoView({block: "nearest"});
  }

  function repositoryNames() {
    return orderedRepositories(Object.keys(data("").repositories).sort());
  }

  function newRepositoryRecord(repo) {
    const record = newRecord(`repository:${repo}`, repo, repo.toLowerCase());
    record.block.dataset.repository = repo;
    record.block.dataset.search = record.searchText;
    record.label = record.summary.querySelector(".settings-row-label");
    record.label.title = repo;
    // pyfltr: allow-comment 閉じた行は略称だけにし、URLは開いた中で確かめる。長いURLで見出しが読めなくなるのを避けるため。
    record.description.textContent = repo;
    record.description.classList.add("settings-repository-url");
    record.current.remove();
    const reorder = element("div", "", "form-actions");
    record.up = button("上へ", () => move(repo, -1), "button-secondary");
    record.down = button("下へ", () => move(repo, 1), "button-secondary");
    reorder.append(record.up, record.down);
    record.description.after(reorder);
    const common = element("fieldset", "", "settings-repository-shared ui-fieldset");
    // pyfltr: allow-comment `atk config repos --help`と同じ区分で、pathとprocess_loop以外は「共有設定」、pathとprocess_loopは「端末ごと」の見出しの下に置く。
    // pyfltr: allow-comment 共有できない登録は、`atk config repos list`と同じ「保存先: この端末だけ」の1行で示す。
    record.sharedLegend = element("legend", "共有設定");
    record.scopeNote = element("p", "保存先: この端末だけ", "secondary-text settings-repository-scope");
    record.scopeNote.hidden = true;
    record.migrationNotes = element("ul", "", "secondary-text settings-repository-migration");
    record.migrationNotes.hidden = true;
    common.append(record.sharedLegend, record.scopeNote, record.migrationNotes);
    const sharedFields = element("div", "", "settings-repository-fields ui-stack");
    sharedFields.dataset.density = "compact";
    const shared = createRow(record, "", sharedFields);
    shared.result.id = `settings-row-result-${nextFieldId()}`;
    shared.draftKey += ":shared";
    for (const [name, choices] of REPOSITORY_SHARED) {
      const wrapper = element("div", "", "settings-field ui-field ui-field-inline");
      const input = control(choices);
      input.dataset.attribute = name;
      const caption = element("label", name);
      caption.htmlFor = input.id;
      wrapper.append(caption, input);
      shared.element.append(wrapper);
      shared.inputs.push(input);
    }
    // pyfltr: allow-comment 公開担当はほかの共有設定と保存先が違うため、同じ「保存」で別の要求として送る。
    const field = element("div", "", "settings-repository-publisher ui-stack");
    field.dataset.density = "compact";
    const owner = createRow(record, "", field);
    owner.result.id = `settings-row-result-${nextFieldId()}`;
    // pyfltr: allow-comment 選択肢は場所ごとの応答で増えるため、選んだだけの担当は書きかけとして残さず、離れる前にも確かめない。
    owner.secret = true;
    const wrapper = element("div", "", "settings-field ui-field ui-field-inline");
    const destination = control([]);
    destination.dataset.viewOnly = "";
    const label = element("label", "publisher");
    label.htmlFor = destination.id;
    wrapper.append(label, destination);
    field.append(wrapper, owner.result);
    owner.inputs.push(destination);
    owner.payload = () => ({
      action: "repo", operation: "publisher", repo, user_instruction: true,
      // pyfltr: allow-comment 名前の末尾のOSは、送り先の指定（ユーザー@ホスト）に含めない。
      publisher: destination.value === data("").publisher_here ? "here" : destination.value.replace(/ \([^()]*\)$/, ""),
    });
    owner.publisherChange = () => ({repo, target: destination.value});
    owner.changedNames = () => "publisher";
    record.publisherRow = owner;
    record.showPublishers = () => {
      const saved = data("").publishers?.[repo] ?? "";
      const places = getState().names.filter(ready).map(host => data(host).publisher_here).filter(Boolean);
      const choices = [...new Set([saved, ...places, ...(owner.saved !== undefined && rowDirty(owner) ? [destination.value] : [])])];
      if (JSON.stringify([...destination.options].map(option => option.value)) !== JSON.stringify(choices)) {
        const selected = destination.value;
        destination.replaceChildren(...choices.map(name => new Option(name || "未設定", name)));
        if (choices.includes(selected)) destination.value = selected;
      }
      reconcileInputs(owner, {raw: saved, fields: [saved], label: saved});
    };
    shared.element.append(field);
    shared.changedNames = () => shared.inputs.filter(input => input.value !== input.dataset.initialValue).map(input => input.dataset.attribute).join("、");
    common.append(shared.element);
    shared.payload = () => {
      const payload = {action: "repo", operation: "set", repo};
      shared.inputs.forEach((input, index) => {
        if (!changesRepositoryField(shared, index)) return;
        const name = input.dataset.attribute;
        payload[name] = ["platforms", "branches", "merge_from"].includes(name) ? joinList(input.value) : input.value;
      });
      return payload;
    };
    // pyfltr: allow-comment ホストごとの欄も共通欄と同じラベルと入力欄の2列にし、同じ節の入力欄の左端と幅をそろえる。
    record.hostBody = element("fieldset", "", "settings-repository-hosts ui-fieldset ui-stack");
    record.hostBody.dataset.separated = "";
    record.hostBody.append(element("legend", "端末ごと"));
    record.rows.append(common, record.hostBody);
    record.footer.after(shared.result);
    record.sharedRow = shared;
    // pyfltr: allow-comment 取り消せない操作のため、保存から離して左端に置き、危険な操作の見た目で示す。
    const remove = button("登録を削除", async () => {
      if (await confirmAction({title: "登録の削除の確認", text: `${repo}の登録を削除しますか？`, action: "削除する", danger: true})) void actions.run("", {action: "repo", operation: "remove", repo}, record.outcome);
    }, "button-danger settings-form-start form-actions-start");
    record.footer.prepend(remove);
    record.collect = () => [shared, owner, ...record.hostRows.values()];
    return record;
  }

  function newRepositoryHostRow(record, repo, host) {
    const group = element("fieldset", "", "settings-repository-host ui-fieldset");
    group.dataset.inlineLegend = "";
    const row = createRow(record, host, group);
    row.result.id = `settings-row-result-${nextFieldId()}`;
    const fields = element("div", "", "settings-repository-host-fields ui-stack");
    fields.dataset.density = "compact";
    group.append(element("legend", hostLabel(host)), fields);
    row.payload = () => {
      const [path, loop] = row.inputs;
      const payload = {action: "repo", operation: "set", repo};
      if (changesRepositoryField(row, 0)) payload.path = path.value;
      if (changesRepositoryField(row, 1)) payload.process_loop = loop.value === "true";
      return payload;
    };
    return row;
  }

  function fillRepositoryHostRow(row, repo) {
    const fields = row.element.querySelector(".settings-repository-host-fields");
    fields.replaceChildren();
    row.inputs = [];
    const entry = getState().entries.get(row.host);
    if (!entry?.data?.settings) {
      // pyfltr: allow-comment 取得中も読み込み後と同じ項目の行を置き、読み込みの前後で後続の行を動かさない。
      if (!entry || entry.state === "loading") {
        for (const title of REPOSITORY_HOST_FIELDS) {
          const wrapper = element("div", "", "settings-field ui-field ui-field-inline");
          wrapper.append(element("label", title), element("span", "取得中", "inline-loading"));
          fields.append(wrapper);
        }
      } else fields.append(element("span", "取得できません", "settings-host-error"));
      fields.append(row.result, row.note);
      return;
    }
    const [pathTitle, loopTitle] = REPOSITORY_HOST_FIELDS;
    const path = control();
    path.setAttribute("aria-label", `${hostLabel(row.host)} ${pathTitle}`);
    const loop = control(["true", "false"], false);
    loop.setAttribute("aria-label", `${hostLabel(row.host)} ${loopTitle}`);
    for (const [title, input] of [[pathTitle, path], [loopTitle, loop]]) {
      const wrapper = element("div", "", "settings-field ui-field ui-field-inline");
      const caption = element("label", title);
      caption.htmlFor = input.id;
      wrapper.append(caption, input);
      fields.append(wrapper);
    }
    fields.append(row.result, row.note);
    row.inputs = [path, loop];
    row.saved = undefined;
    const attributes = entry.data.repositories?.[repo];
    reconcileInputs(row, {raw: JSON.stringify(repositoryHostValues(attributes)), fields: repositoryHostValues(attributes), label: ""});
    row.note.textContent = "";
    row.note.hidden = !row.note.textContent;
  }

  function reconcileRepositories() {
    const local = data("")?.repositories;
    const group = sections.get("repos");
    if (!local) return;
    for (const [repo, record] of repositories) {
      if (repo && !Object.hasOwn(local, repo) && !record.sharedRow.pending && !record.publisherRow.pending) {
        record.block.remove();
        repositories.delete(repo);
      }
    }
    const ordered = repositoryNames();
    for (const [position, repo] of ordered.entries()) {
      const attributes = local[repo];
      let record = repositories.get(repo);
      if (!record) {
        record = newRepositoryRecord(repo);
        repositories.set(repo, record);
      }
      record.showPublishers();
      record.up.disabled = position === 0;
      record.down.disabled = position === ordered.length - 1;
      const values = repositoryValues(attributes);
      reconcileInputs(record.sharedRow, {raw: JSON.stringify(values), fields: values, label: ""});
      for (const [index, host] of getState().names.entries()) {
        let row = record.hostRows.get(host);
        const attributesHere = data(host)?.repositories?.[repo];
        if (!row) {
          row = newRepositoryHostRow(record, repo, host);
          record.hostRows.set(host, row);
          fillRepositoryHostRow(row, repo);
        } else if (!row.inputs.length || !ready(host)) fillRepositoryHostRow(row, repo);
        else reconcileInputs(row, {raw: JSON.stringify(repositoryHostValues(attributesHere)),
          fields: repositoryHostValues(attributesHere), label: ""});
        place(record.hostBody, row.element, index + 1);
      }
      for (const [host, row] of record.hostRows) {
        if (!getState().names.includes(host)) {
          row.element.remove();
          record.hostRows.delete(host);
        }
      }
      const shortName = attributes.short_name ?? "";
      const displayName = repositoryShortName(repo, shortName);
      record.label.textContent = displayName;
      record.up.setAttribute("aria-label", `${displayName}を上へ`);
      record.down.setAttribute("aria-label", `${displayName}を下へ`);
      record.searchText = `${repo} ${shortName}`.toLowerCase();
      record.block.dataset.search = record.searchText;
      record.scopeNote.hidden = !data("")?.repository_scopes?.[repo];
      const notes = (data("")?.migration_notices ?? []).filter(notice => notice.target === repo);
      record.migrationNotes.replaceChildren(...notes.map(notice => element("li", `共有設定への移行: ${notice.detail}`)));
      record.migrationNotes.hidden = notes.length === 0;
      place(group, record.block, position + 1);
    }
    place(group, addRepositoryEditor(), repositories.size + 1);
  }

  let addRepository;
  function addRepositoryEditor() {
    if (addRepository) return addRepository;
    addRepository = element("details", "", "settings-row ui-disclosure-row");
    addRepository.dataset.repositoryAdd = "";
    addRepository.append(element("summary", "リポジトリを追加"));
    const form = element("form", "", "settings-add-repository ui-stack");
    form.dataset.density = "compact";
    const output = element("p", "", "settings-row-result");
    output.setAttribute("role", "status");
    const fields = {};
    // pyfltr: allow-comment 追加の時のpathはserveの端末の値だけを保存するため、開いた行と同じく「端末ごと」とホスト名の見出しの下に置く。
    const hostFields = element("div", "", "settings-repository-host-fields ui-stack");
    hostFields.dataset.density = "compact";
    const host = element("fieldset", "", "settings-repository-host ui-fieldset");
    host.dataset.inlineLegend = "";
    host.append(element("legend", hostLabel("")), hostFields);
    const hosts = element("fieldset", "", "settings-repository-hosts ui-fieldset ui-stack");
    hosts.dataset.separated = "";
    hosts.append(element("legend", "端末ごと"), host);
    for (const [name, choices] of [["repo"], ...REPOSITORY_SHARED, ["path"]]) {
      const wrapper = element("div", "", "settings-field ui-field ui-field-inline");
      const input = control(choices);
      const caption = element("label", name);
      caption.htmlFor = input.id;
      wrapper.append(caption, input);
      (name === "path" ? hostFields : form).append(wrapper);
      fields[name] = input;
    }
    form.append(hosts);
    fields.repo.required = true;
    setValue(fields.edit, "deny");
    setValue(fields.platforms, "linux,windows");
    const submit = element("button", "追加", "button-primary");
    submit.type = "submit";
    const footer = element("div", "", "form-actions settings-form-actions");
    output.className = "settings-item-result";
    footer.append(output, submit);
    form.append(footer);
    const draft = bindFormDraft({key: "repository-add", controls: Object.values(fields), before: footer});
    form.addEventListener("submit", event => {
      event.preventDefault();
      const payload = {action: "repo", operation: "add", repo: fields.repo.value, edit: fields.edit.value, platforms: joinList(fields.platforms.value)};
      for (const name of ["branches", "default_branch", "path", "short_name"]) {
        if (fields[name].value) payload[name] = fields[name].value;
      }
      if (fields.merge_from.value) payload.merge_from = joinList(fields.merge_from.value);
      void actions.run("", payload, output).then(saved => {
        if (!saved) return;
        for (const input of Object.values(fields)) input.value = input.dataset.initialValue ?? "";
        draft.store();
        addRepository.open = false;
      });
    });
    const body = element("div", "", "settings-row-body ui-disclosure-row-body");
    body.append(form);
    addRepository.append(body);
    return addRepository;
  }

  return reconcileRepositories;
}
