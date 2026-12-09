import {BOOLEAN_LABELS, SERVE_HOST} from "./common.js";
import {button, changesRepositoryField, control, createRow, element, hostLabel, joinList, place, setValue, nextFieldId} from "./settings_parts.js";

const REPOSITORY_SHARED = [
  ["edit", "編集可否", ["allow", "awi", "deny"]],
  ["platforms", "検証OS（カンマ区切り）"],
  ["branches", "系統（カンマ区切り）"],
  ["default_branch", "省略時の系統"],
  ["merge_from", "リリース前に取り込む系統（対象=取込元、カンマ区切り）"],
  ["short_name", "短縮名"],
];
const REPOSITORY_HOST_FIELDS = ["ワークツリー", "process-loopの対象"];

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

  function newRepositoryRecord(repo) {
    const record = newRecord(`repository:${repo}`, repo, repo.toLowerCase());
    record.block.dataset.repository = repo;
    record.block.dataset.search = record.searchText;
    record.label = record.summary.querySelector(".settings-row-label");
    record.label.title = repo;
    // pyfltr: allow-comment 見出しを短縮名にした行でも、どの登録かを見分けられるようリポジトリURLを補足に残す。
    record.url = element("span", repo, "settings-repository-url secondary-text");
    record.label.after(record.url);
    record.description.remove();
    record.summary.removeAttribute("aria-describedby");
    const common = element("fieldset", "", "settings-repository-shared");
    record.sharedLegend = element("legend", "共通");
    record.scopeNote = element("p", "", "secondary-text settings-repository-scope");
    record.scopeNote.hidden = true;
    record.migrationNotes = element("ul", "", "secondary-text settings-repository-migration");
    record.migrationNotes.hidden = true;
    common.append(record.sharedLegend, record.scopeNote, record.migrationNotes);
    const shared = createRow(record, "", element("div", "", "settings-repository-fields"));
    shared.result.id = `settings-row-result-${nextFieldId()}`;
    for (const [name, label, choices] of REPOSITORY_SHARED) {
      const wrapper = element("div", "", "settings-field");
      const input = control(choices);
      input.dataset.attribute = name;
      const caption = element("label", label);
      caption.htmlFor = input.id;
      wrapper.append(caption, input);
      shared.element.append(wrapper);
      shared.inputs.push(input);
    }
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
    shared.describe = () => "保存しました。";
    const table = element("table", "", "settings-repository-hosts");
    table.createCaption().textContent = "ホストごと";
    const head = table.createTHead().insertRow();
    for (const title of ["ホスト", ...REPOSITORY_HOST_FIELDS]) {
      const cell = element("th", title);
      cell.scope = "col";
      head.append(cell);
    }
    record.hostBody = table.createTBody();
    record.rows.append(common, table);
    record.footer.after(shared.result);
    record.sharedRow = shared;
    // pyfltr: allow-comment 取り消せない操作のため、保存から離して左端に置き、危険な操作の見た目で示す。
    const remove = button("登録を削除", () => {
      if (window.confirm(`${repo}の登録を削除しますか？`)) actions.run("", {action: "repo", operation: "remove", repo}, record.outcome);
    }, "button-danger settings-repository-remove");
    record.footer.prepend(remove);
    record.collect = () => [shared, ...record.hostRows.values()];
    return record;
  }

  function newRepositoryHostRow(record, repo, host) {
    const tr = element("tr");
    const row = createRow(record, host, tr);
    row.result.id = `settings-row-result-${nextFieldId()}`;
    const name = element("th", hostLabel(host));
    name.scope = "row";
    tr.append(name, element("td"), element("td"));
    row.payload = () => {
      const [path, loop] = row.inputs;
      const payload = {action: "repo", operation: "set", repo};
      if (changesRepositoryField(row, 0)) payload.path = path.value;
      if (changesRepositoryField(row, 1)) payload.process_loop = loop.value === "true";
      return payload;
    };
    row.describe = () => "保存しました。";
    return row;
  }

  function fillRepositoryHostRow(row, repo) {
    const tr = row.element;
    const [, pathCell, loopCell] = tr.cells;
    pathCell.replaceChildren();
    loopCell.replaceChildren();
    row.inputs = [];
    const entry = getState().entries.get(row.host);
    if (!entry?.data?.settings) {
      if (!entry || entry.state === "loading") pathCell.append(element("span", "取得中", "inline-loading"));
      else pathCell.append(element("span", "取得できません", "settings-host-error"));
      loopCell.append(row.result, row.note);
      return;
    }
    // pyfltr: allow-comment 狭い幅は列見出しを隠すため、各欄に項目名を出す。読み上げは入力欄のaria-labelが担う。
    const fieldLabel = text => {
      const label = element("span", text, "settings-repository-field-label");
      label.setAttribute("aria-hidden", "true");
      return label;
    };
    const [pathTitle, loopTitle] = REPOSITORY_HOST_FIELDS;
    const path = control();
    path.setAttribute("aria-label", `${hostLabel(row.host)}の${pathTitle}`);
    const loop = control(["true", "false"], false, BOOLEAN_LABELS);
    loop.setAttribute("aria-label", `${hostLabel(row.host)}の${loopTitle}`);
    pathCell.append(fieldLabel(pathTitle), path);
    loopCell.append(fieldLabel(loopTitle), loop, row.result, row.note);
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
      if (repo && !Object.hasOwn(local, repo) && !record.sharedRow.pending) {
        record.block.remove();
        repositories.delete(repo);
      }
    }
    const ordered = Object.entries(local).sort(([left], [right]) => left < right ? -1 : left > right ? 1 : 0);
    for (const [position, [repo, attributes]] of ordered.entries()) {
      let record = repositories.get(repo);
      if (!record) {
        record = newRepositoryRecord(repo);
        repositories.set(repo, record);
      }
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
        place(record.hostBody, row.element, index);
      }
      for (const [host, row] of record.hostRows) {
        if (!getState().names.includes(host)) {
          row.element.remove();
          record.hostRows.delete(host);
        }
      }
      const shortName = attributes.short_name ?? "";
      record.label.textContent = shortName || repo;
      record.url.hidden = !shortName;
      record.searchText = `${repo} ${shortName}`.toLowerCase();
      record.block.dataset.search = record.searchText;
      record.current.textContent = `編集可否: ${attributes.edit ?? "deny"}`;
      const scope = data("")?.repository_scopes?.[repo];
      record.sharedLegend.textContent = scope ? "この端末だけの属性" : "共通";
      record.scopeNote.textContent = scope ?? "";
      record.scopeNote.hidden = !scope;
      const notes = (data("")?.migration_notices ?? []).filter(notice => notice.target === repo);
      record.migrationNotes.replaceChildren(...notes.map(notice => element("li", `共有設定へ移した時の調整: ${notice.detail}`)));
      record.migrationNotes.hidden = notes.length === 0;
      place(group, record.block, position + 1);
    }
    place(group, addRepositoryEditor(), repositories.size + 1);
  }

  let addRepository;
  function addRepositoryEditor() {
    if (addRepository) return addRepository;
    addRepository = element("details", "", "settings-row");
    addRepository.dataset.repositoryAdd = "";
    addRepository.append(element("summary", "リポジトリを追加"));
    const form = element("form", "", "settings-add-repository");
    const output = element("p", "", "settings-row-result");
    output.setAttribute("role", "status");
    const fields = {};
    for (const [name, label, choices] of [["repo", "リポジトリID・URL・ファイルパス"], ...REPOSITORY_SHARED, ["path", `ワークツリー（${SERVE_HOST}）`]]) {
      const wrapper = element("div", "", "settings-field");
      const input = control(choices);
      const caption = element("label", label);
      caption.htmlFor = input.id;
      wrapper.append(caption, input);
      form.append(wrapper);
      fields[name] = input;
    }
    fields.repo.required = true;
    setValue(fields.edit, "deny");
    setValue(fields.platforms, "linux,windows");
    const submit = element("button", "追加", "button-primary");
    submit.type = "submit";
    const footer = element("div", "", "form-actions");
    footer.append(submit);
    form.append(footer, output);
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
        addRepository.open = false;
      });
    });
    addRepository.append(form);
    return addRepository;
  }

  return reconcileRepositories;
}
