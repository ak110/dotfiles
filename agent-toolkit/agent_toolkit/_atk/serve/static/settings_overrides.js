import {formatCliTime} from "./common.js";
import {confirmAction} from "./confirm_dialog.js";
import {draftKeys, forgetDraft} from "./drafts.js";
import {holdFocus, recordItems} from "./focus_keeper.js";
import {createOperation, nameResult, resultElement, resultTextId, showResult, writeResult} from "./operation.js";
import {button, control, createRow, createSettingsHostRow, element, hostLabel, nextFieldId, rowDirty, withSaved} from "./settings_parts.js";

const RESERVE_KEY = "claude_weekly_reserve";
const isoTime = value => value ? new Date(value).toISOString() : null;

export function createOverrideSections({temporaries, data, ready, newRecord, reconcileInputs, actions}) {
  const valuesOf = host => data(host).temporary.values;
  const editable = (host, key) => {
    const item = data(host).settings[key];
    return Boolean(item?.temporary && !item.read_only);
  };
  const sharedKeys = host => Object.keys(valuesOf(host)).filter(key => key !== RESERVE_KEY);
  const visibleRows = record => [...record.hostRows.values()].filter(row => !row.element.hidden);

  function newRow(record, host, key, caption) {
    const {wrapper, label, value} = createSettingsHostRow(host, caption);
    const row = createRow(record, host, wrapper);
    Object.assign(row, {key, savedName: key, draftKey: `temporary:${host}:${key}`, value});
    row.result.id = `settings-row-result-${nextFieldId()}`;
    row.note.id = `${row.result.id}-note`;
    wrapper.append(row.result, row.note);
    row.setInput = input => {
      label.htmlFor = input.id;
      input.setAttribute("aria-describedby", `${resultTextId(row.result)} ${row.note.id}`);
      value.append(input);
      row.inputs = [input];
    };
    return row;
  }

  function newValueRow(record, host, key) {
    const row = newRow(record, host, key, key);
    row.element.dataset.temporaryKey = key;
    if (editable(host, key)) {
      const {choices, stage} = data(host).settings[key];
      row.setInput(control(choices, Boolean(stage)));
      row.payload = () => ({key, value: row.inputs[0].value, ...record.deadlineChange()});
    } else {
      row.text = element("span");
      row.value.append(row.text);
    }
    const removed = resultElement("settings-row-result");
    row.removal = createOperation(removed, {name: () => `${record.name}の${key}`});
    row.element.append(removed);
    // SSH先への個別の解除は、サーバーがSSH先で変更できる設定だけを受け付ける。 pyfltr: allow-comment(外部制約)
    if (!host || row.inputs.length) {
      row.remove = button("", () => void remove(row));
      row.element.append(row.remove);
    }
    record.hostRows.set(key, row);
    record.adder.before(row.element);
    return row;
  }

  function drop(row) {
    const {item: record} = row;
    forgetDraft(row.draftKey);
    // 解除の失敗は、消えた行の場所に出す。離れた場所では、見える位置へ送った時に、ほかの行の失敗が隠れる。
    // pyfltr: allow-comment(判断の理由)
    if (row.removing) {
      writeResult(record.removed, "");
      row.element.replaceWith(record.removed);
    } else row.element.remove();
    record.hostRows.delete(row.key);
  }

  async function remove(row) {
    const {host, key, item: record} = row;
    if (row.removal.running) return;
    if (row.added && !row.pending) {
      drop(row);
      sync(record);
      record.block.dispatchEvent(new Event("change", {bubbles: true}));
      record.picker.focus();
      return;
    }
    const addition = row.added && row.pending;
    if (addition) {
      // 取消後の読み直しでは保存先の値を表示する。取消の後に書き直した分は通常の編集として残す。 pyfltr: allow-comment(判断の理由)
      const [input] = row.inputs;
      input.value = input.dataset.initialValue;
      addition.values[0] = input.value;
      addition.changed[0] = false;
      addition.cancelled = true;
      forgetDraft(row.draftKey);
    }
    const removal = record.track();
    row.removing = true;
    await actions.run(host, {action: "temporary-remove", key}, row.removal, row.remove, {
      verb: "解除", removal, settled: () => !Object.hasOwn(valuesOf(host), key),
      done() {
        // 追加の保存が断られた後に解除した行は、未保存の入力として残っている。応答を待つ間に押した保存がある行は、その結果を示すために残す。
        // pyfltr: allow-comment(判断の理由)
        if (record.hostRows.get(key) === row && row.removing && !row.pending && !Object.hasOwn(valuesOf(host), key)) {
          drop(row);
          record.block.dispatchEvent(new Event("change", {bubbles: true}));
        }
        return `${record.name}の${key}を解除しました。`;
      },
      failed(message) {
        if (addition?.conflict) {
          writeResult(row.result, "");
          message = `追加は保存されませんでした。${message}`;
        }
        if (row.element.isConnected) row.removal.show(message, "error");
        else showResult(record.removed, `${key}: ${message}`, "error");
      },
    });
    row.removing = false;
    sync(record);
  }

  async function removeAll(record, host, clear) {
    const size = Object.keys(valuesOf(host)).length;
    if (!size || record.clearing.running) return;
    const removal = record.track();
    if (!await confirmAction({title: "全解除の確認", text: `${hostLabel(host)}の一時指定${size}件をすべて解除しますか？指定した値は残りません。`,
      action: "全解除する", danger: true})) {
      removal.finish();
      return;
    }
    const rows = [...record.hostRows.values()].filter(row => !row.added);
    for (const row of rows) row.removing = true;
    await actions.run(host, {action: "temporary-clear"}, record.clearing, clear, {
      verb: "解除", removal, settled: () => !Object.keys(valuesOf(host)).length,
      done: () => `${record.name}をすべて解除しました。`,
    });
    for (const row of rows) row.removing = false;
  }

  function add(record, host, key) {
    let row = record.hostRows.get(key);
    if (!row) {
      row = newValueRow(record, host, key);
      row.added = true;
      reconcile(row);
    }
    const [input] = row.inputs;
    input.value = data(host).settings[key].effective ?? "";
    if (input.matches("select") && input.selectedIndex < 0) input.selectedIndex = 0;
    record.picker.value = "";
    input.dispatchEvent(new Event("input", {bubbles: true}));
    sync(record);
    input.focus();
  }

  function newUntilRow(record, host) {
    const row = newRow(record, host, "until", "until");
    const input = control();
    input.type = "datetime-local";
    input.step = "1";
    row.setInput(input);
    for (const kind of ["keydown", "input"]) input.addEventListener(kind, () => input.scrollIntoView({block: "nearest"}));
    row.note.hidden = false;
    row.note.setAttribute("role", "status");
    record.deadlineChange = () => input.value === input.dataset.initialValue ? {action: "temporary-value"} :
      {action: "temporary", until: isoTime(input.value)};
    row.payload = () => ({action: "temporary"});
    // 値と一緒に変えた期限は、期限のない値を残さないように値の保存へ載せる。ここでは、載せて保存できなかった分だけを送る。
    // pyfltr: allow-comment(判断の理由)
    row.followUp = ([submitted], {values}, conflict) => {
      if (conflict) return {saved: false};
      if (input.dataset.initialValue === submitted) return {saved: true};
      const {settings} = data(host);
      const rank = key => Number(Boolean(settings[key]?.error)) * 2 + Number(Boolean(settings[key]?.stage));
      const [key] = Object.keys(values).filter(name => name !== RESERVE_KEY && editable(host, name)).sort((left, right) => rank(left) - rank(right));
      if (!key) return {reason: "期限は項目と一緒に保存します。「追加」で項目を選んでください。"};
      return {payload: {action: "temporary", key, value: values[key], until: isoTime(submitted)}};
    };
    return row;
  }

  function showUntilNote(record, host) {
    const {note, inputs: [until]} = record.untilRow;
    const error = data(host).temporary.errors?.until;
    const except = Object.hasOwn(valuesOf(host), RESERVE_KEY) ? `（${RESERVE_KEY}を除く）` : "";
    const text = error && !until.value ? `${error}今より後の日時を指定するか、一時指定を解除してください。` :
      sharedKeys(host).length && until.value !== until.dataset.initialValue ?
        `このホストの一時指定すべて${except}の期限を${until.value ? "変更" : "解除"}します。` : "";
    if (note.textContent !== text) note.textContent = text;
    if (text) note.dataset.notice = text;
  }

  function newTemporaryRecord(host) {
    const record = newRecord(`temporary:${host}`, hostLabel(host), "", `一時指定（${hostLabel(host)}）`);
    // 押した時の値と期限を控え、待っている間はこの画面で成功した操作だけを反映する。再取得には他端末の変更も混ざる。
    // pyfltr: allow-comment(判断の理由)
    const waiting = new Set();
    record.track = () => {
      const edit = {
        temporary: data(host).temporary,
        check(request) {
          const {values, until, claude_weekly_reserve_until: reserveUntil} = edit.temporary;
          if (request.key) request.expected = values[request.key] ?? null;
          if (request.action === "temporary-value") return;
          if (request.key !== RESERVE_KEY) request.expected_until = until ?? null;
          if (!request.key || request.key === RESERVE_KEY) request.expected_reserve_until = reserveUntil ?? null;
          if (request.action !== "temporary-remove") request.expected_values = values;
        },
        finish(request, result) {
          waiting.delete(edit);
          if (!result) return;
          if (request.action === "temporary" || request.action === "temporary-value") {
            record.hostRows.get(request.key)?.removal.show("");
          }
          for (const next of waiting) next.temporary = withSaved(next, request, result.public_value).temporary;
        },
      };
      waiting.add(edit);
      return edit;
    };
    record.block.dataset.temporaryHost = host;
    record.summary.removeAttribute("aria-describedby");
    record.description.remove();
    record.form.classList.add("settings-temporary-form");
    record.submit.textContent = "一時指定を保存";
    const adder = createSettingsHostRow(host, "追加");
    record.adder = adder.wrapper;
    record.picker = control([]);
    record.picker.dataset.viewOnly = "";
    adder.label.htmlFor = record.picker.id;
    // 閉じた選択欄では、矢印キーを押すたびに`change`が起きる。選び終えたことはボタンで受ける。 pyfltr: allow-comment(外部制約)
    record.addButton = button("追加する", () => {
      if (record.picker.value) add(record, host, record.picker.value);
    }, "button-secondary");
    record.picker.addEventListener("change", () => showAddable(record));
    adder.value.append(record.picker);
    record.adder.append(record.addButton);
    record.removed = resultElement("settings-row-result");
    nameResult(record.removed, () => record.name);
    // 語は`atk config temporary set`の引数にそろえる。 pyfltr: allow-comment(判断の理由)
    record.untilRow = newUntilRow(record, host);
    record.rows.append(record.removed, record.adder, record.untilRow.element);
    const failure = resultElement("settings-row-result");
    record.clearing = createOperation(failure, {name: () => record.name});
    record.clear = button("一時指定を全解除", () => void removeAll(record, host, record.clear), "button-danger");
    const clearing = element("div", "", "ui-stack");
    clearing.dataset.density = "compact";
    const clearActions = element("div", "", "ui-actions");
    clearActions.append(record.clear);
    clearing.append(clearActions, failure);
    record.form.append(clearing);
    record.collect = () => [...record.hostRows.values(), record.untilRow];
    record.form.addEventListener("input", ({target}) => {
      if (target !== record.picker) writeResult(record.removed, "");
      if (!record.clearing.running) writeResult(failure, "");
      const row = record.collect().find(({inputs}) => inputs.includes(target));
      if (row?.removal) {
        // 解除の応答を待つ間に入力し直した行は、解除が成功しても編集を続ける。 pyfltr: allow-comment(判断の理由)
        row.removing = false;
        if (!row.removal.running) row.removal.show("");
      }
    });
    record.changed = () => showUntilNote(record, host);
    record.block.addEventListener("change", () => sync(record));
    temporaries.set(host, record);
    for (const name of draftKeys(`temporary:${host}:`)) {
      const key = name.slice(`temporary:${host}:`.length);
      if (!editable(host, key) || Object.hasOwn(valuesOf(host), key)) continue;
      const row = newValueRow(record, host, key);
      row.added = true;
      reconcile(row);
      if (!row.offered && !rowDirty(row)) drop(row);
    }
    return record;
  }

  function reconcile(row) {
    const {host, key} = row;
    const {errors = {}, until, [`${RESERVE_KEY}_until`]: reserveUntil} = data(host).temporary;
    const saved = valuesOf(host)[key];
    if (row.inputs.length) {
      reconcileInputs(row, {raw: saved ?? null, fields: [saved ?? ""], label: saved ?? "なし"});
      const item = data(host).settings[key];
      row.editingError = !row.added && !errors.until && item.source === "一時指定" && item.error || null;
      row.note.textContent = !rowDirty(row) && row.editingError || "";
    } else {
      const error = key === RESERVE_KEY ? errors[`${RESERVE_KEY}_until`] : "";
      row.text.textContent = key === RESERVE_KEY && !error ? `${saved}（until: ${formatCliTime(reserveUntil ?? until)}）` : saved;
      row.note.textContent = error || "";
    }
    row.note.hidden = !row.note.textContent;
  }

  function showAddable(record) {
    record.addButton.setAttribute("aria-disabled", String(!record.picker.value));
  }

  function sync(record) {
    const {host} = record.untilRow;
    for (const row of [...record.hostRows.values()]) {
      if (row.added && !record.block.open && !row.offered && !rowDirty(row)) {
        drop(row);
        continue;
      }
      row.element.hidden = Boolean(row.added && row.offered);
      if (!row.remove || row.removal.running) continue;
      const label = row.added ? "取消" : "解除";
      row.remove.textContent = label;
      row.remove.className = row.added ? "button-secondary" : "button-danger";
      row.remove.setAttribute("aria-label", `${row.key}${row.added ? "の" : "を"}${label}`);
    }
    const shown = new Set(visibleRows(record).map(({key}) => key));
    const available = Object.keys(data(host).settings).filter(key => editable(host, key) && !shown.has(key));
    if (record.available !== available.join("\n")) {
      record.available = available.join("\n");
      const chosen = record.picker.value;
      record.picker.replaceChildren(new Option("項目を選ぶ", ""), ...available.map(key => new Option(key, key)));
      if (available.includes(chosen)) record.picker.value = chosen;
    }
    showAddable(record);
    record.adder.hidden = !available.length;
  }

  function renderTemporary(host) {
    if (!data(host)?.temporary || !ready(host)) {
      temporaries.get(host)?.block.remove();
      temporaries.delete(host);
      return;
    }
    const record = temporaries.get(host) ?? newTemporaryRecord(host);
    const restoreFocus = holdFocus(record.block, {fallback: () => record.summary});
    const restoreRowFocus = holdFocus(record.rows, {
      items: recordItems(record.hostRows, row => row.element), fallback: (_item, near) => [...near(), record.picker],
    });
    const values = valuesOf(host);
    for (const row of [...record.hostRows.values()]) {
      const present = Object.hasOwn(values, row.key);
      // 取消後の再入力は、途中で保存された同じ値ではなく解除後の空欄と比べる。 pyfltr: allow-comment(判断の理由)
      if (!present && row.removal.running && !row.removing && row.inputs.length) row.inputs[0].dataset.initialValue = "";
      if (Boolean(row.inputs.length) !== editable(host, row.key)) drop(row);
      else if (present) row.added = false;
      else if (!row.added) {
        if (!row.pending && (row.removing || !rowDirty(row) && !row.offered)) drop(row);
        else row.added = true;
      }
    }
    for (const key of Object.keys(values)) if (!record.hostRows.has(key)) newValueRow(record, host, key);
    record.hostRows.forEach(reconcile);
    const {until, errors = {}} = data(host).temporary;
    // 欄の値は、秒が0の時に秒を省いた形になる。 pyfltr: allow-comment(外部制約)
    const text = sharedKeys(host).length && until && !errors.until ? formatCliTime(until).slice(0, 19).replace(/(T..:..):00$/, "$1") : "";
    reconcileInputs(record.untilRow, {raw: errors.until ?? text, fields: [text], label: text.replace("T", " ") || "なし"});
    sync(record);
    const size = Object.keys(values).length;
    record.current.textContent = size ? `${size}件` : "なし";
    record.clear.classList.toggle("settings-reserved", !size);
    restoreRowFocus();
    restoreFocus();
  }

  return {renderTemporary};
}
