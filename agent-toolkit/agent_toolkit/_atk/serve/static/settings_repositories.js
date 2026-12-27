import {orderedRepositories, placeNodes, repositoryShortName, saveRepositoryOrder} from "./common.js";
import {confirmAction} from "./confirm_dialog.js";
import {bindFormDraft} from "./drafts.js";
import {firstControl, holdFocus, recordItems} from "./focus_keeper.js";
import {createOperation, resultElement, showResult, writeResult} from "./operation.js";
import {SECTION_HEAD, button, changesRepositoryField, control, createRow, element, focusedField, hostLabel, joinList, onItemClose, rowDirty, setValue, nextFieldId, returnResult, showResultIn} from "./settings_parts.js";

// 項目名は`atk config repos list`の出力のキーにそろえ、画面だけの和訳にしない。 pyfltr: allow-comment(判断の理由)
const REPOSITORY_SHARED = [
  ["edit", ["allow", "awi", "deny"]],
  ["platforms"],
  ["branches"],
  ["default_branch"],
  ["merge_from"],
  ["short_name"],
];
const REPOSITORY_HOST_FIELDS = ["path", "process_loop"];

export async function confirmPublisher(rows) {
  const change = rows.find(row => row.publisherChange)?.publisherChange();
  return !change || confirmAction({
    title: "公開担当の変更の確認", text: `${change.repo} の公開担当を ${change.target} に変更しますか？`, action: "保存",
  });
}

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
      writeResult(record.outcome, "表示順を保存できません。ブラウザーのサイトデータの設定を確認してください。", "error");
      return;
    }
    reconcileRepositories();
    const control = offset < 0 ? record.up : record.down;
    (control.disabled ? record.summary : control).focus();
    record.summary.scrollIntoView({block: "nearest"});
  }

  // 登録の削除の結果は、消えた行の場所に出す。 pyfltr: allow-comment(判断の理由)
  const removed = resultElement("settings-row-result");
  let removedAt = 0;

  function repositoryNames() {
    return orderedRepositories(Object.keys(data("").repositories).sort());
  }

  function newRepositoryRecord(repo) {
    const record = newRecord(`repository:${repo}`, repo, repo.toLowerCase());
    record.block.dataset.repository = repo;
    record.block.dataset.search = record.searchText;
    record.label = record.summary.querySelector(".settings-row-label");
    record.label.title = repo;
    record.description.textContent = repo;
    record.description.classList.add("settings-repository-url");
    record.current.remove();
    const reorder = element("div", "", "form-actions");
    record.up = button("上へ", () => move(repo, -1), "button-secondary");
    record.down = button("下へ", () => move(repo, 1), "button-secondary");
    reorder.append(record.up, record.down);
    record.description.after(reorder);
    const common = element("fieldset", "", "settings-repository-shared ui-fieldset ui-stack");
    common.dataset.density = "compact";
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
    const field = element("div", "", "settings-repository-publisher ui-stack");
    field.dataset.density = "compact";
    const owner = createRow(record, "", field);
    owner.result.id = `settings-row-result-${nextFieldId()}`;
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
    record.hostBody = element("fieldset", "", "settings-repository-hosts ui-fieldset ui-stack");
    record.hostBody.dataset.separated = "";
    record.hostBody.append(element("legend", "端末ごと"));
    record.rows.append(common, record.hostBody);
    record.footer.after(shared.result);
    record.sharedRow = shared;
    const removal = createOperation(record.outcome);
    const remove = button("登録を削除", async () => {
      if (await confirmAction({title: "登録の削除の確認", text: `${repo}の登録を削除しますか？`, action: "削除する", danger: true})) void actions.run("", {action: "repo", operation: "remove", repo}, removal, remove, {
        verb: "削除", settled: () => !Object.hasOwn(data("").repositories, repo),
        done() {
          showResult(removed, `${repo}の登録を削除しました。`, "success");
          return "";
        },
      });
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
    const fields = element("div", "", "settings-repository-host-fields ui-stack ui-field-row");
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
    returnResult(row.result);
    fields.replaceChildren();
    row.inputs = [];
    const entry = getState().entries.get(row.host);
    if (!entry?.data?.settings) {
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
    const restoreFocus = holdFocus(group, {
      items: recordItems(repositories, record => record.block),
      fallback: (item, near) => [firstControl(item), ...near(), addRepositoryEditor().querySelector("summary")],
    });
    for (const [repo, record] of repositories) {
      if (repo && !Object.hasOwn(local, repo) && !record.sharedRow.pending && !record.publisherRow.pending) {
        removedAt = [...repositories.values()].filter(({block}) => block.compareDocumentPosition(record.block) & Node.DOCUMENT_POSITION_FOLLOWING).length;
        writeResult(removed, "");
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
      for (const host of getState().names) {
        let row = record.hostRows.get(host);
        const attributesHere = data(host)?.repositories?.[repo];
        if (!row) {
          row = newRepositoryHostRow(record, repo, host);
          record.hostRows.set(host, row);
          fillRepositoryHostRow(row, repo);
        } else if (!row.inputs.length || !ready(host)) fillRepositoryHostRow(row, repo);
        else reconcileInputs(row, {raw: JSON.stringify(repositoryHostValues(attributesHere)),
          fields: repositoryHostValues(attributesHere), label: ""});
      }
      for (const host of [...record.hostRows.keys()]) if (!getState().names.includes(host)) record.hostRows.delete(host);
      placeNodes(record.hostBody, [record.hostBody.querySelector("legend"),
        ...getState().names.map(host => record.hostRows.get(host).element)]);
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
    }
    // 一覧から消えても、送信中のリポジトリは結果を出すまで後ろに残す。 pyfltr: allow-comment(判断の理由)
    const blocks = [...new Set([...ordered, ...repositories.keys()])].map(repo => repositories.get(repo).block);
    blocks.splice(removedAt, 0, removed);
    placeNodes(group, [...group.querySelectorAll(SECTION_HEAD), ...blocks, addRepositoryEditor()]);
    restoreFocus();
  }

  let addRepository;
  function addRepositoryEditor() {
    if (addRepository) return addRepository;
    addRepository = element("details", "", "settings-row ui-disclosure-row");
    addRepository.dataset.repositoryAdd = "";
    addRepository.append(element("summary", "リポジトリを追加"));
    const form = element("form", "", "settings-add-repository ui-stack");
    form.dataset.density = "compact";
    const output = resultElement("settings-item-result");
    const operation = createOperation(output);
    const fields = {};
    const hostFields = element("div", "", "settings-repository-host-fields ui-stack ui-field-row");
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
    footer.append(output, submit);
    form.append(footer);
    const draft = bindFormDraft({
      key: "repository-add", controls: Object.values(fields), before: form.firstElementChild, busy: () => operation.running,
    });
    onItemClose(addRepository, draft.close);
    form.addEventListener("submit", event => {
      event.preventDefault();
      const payload = {action: "repo", operation: "add", repo: fields.repo.value, edit: fields.edit.value, platforms: joinList(fields.platforms.value)};
      for (const name of ["branches", "default_branch", "path", "short_name"]) {
        if (fields[name].value) payload[name] = fields[name].value;
      }
      if (fields.merge_from.value) payload.merge_from = joinList(fields.merge_from.value);
      const field = focusedField(form);
      if (!operation.running) returnResult(output);
      writeResult(removed, "");
      void actions.run("", payload, operation, submit, {
        verb: "追加",
        done({warning}) {
          for (const input of Object.values(fields)) input.value = input.dataset.initialValue ?? "";
          if (form.contains(document.activeElement)) addRepository.querySelector("summary").focus();
          addRepository.open = false;
          return warning ? {message: `追加しました。${warning}`, tone: "warning"} : "";
        },
        failed(message) {
          if (field) showResultIn(output, field);
          operation.show(message, "error");
        },
      }).then(outcome => {
        if (outcome?.state === "done") draft.store();
      });
    });
    const body = element("div", "", "settings-row-body ui-disclosure-row-body");
    body.append(form);
    addRepository.append(body);
    return addRepository;
  }

  return reconcileRepositories;
}
