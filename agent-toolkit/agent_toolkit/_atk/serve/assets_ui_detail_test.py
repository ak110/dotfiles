from agent_toolkit._testing.serve_support import _run_node_ui


def test_assets_render_all_frontmatter_without_repeating_detail_badges() -> None:
    result = _run_node_ui(
        """
displayEntry({
  kind: 'awi', state: 'inbox', filename: 'entry.md', answered: null,
  target_repo: 'legacy/repo', source: 'legacy', updated_at: '2026-11-30T00:00:00+09:00',
  frontmatter_entries: [
    {key: {type: 'str', value: 'type'}, value: 'awi'},
    {key: {type: 'str', value: 'target_repo'}, value: 'example/repo'},
    {key: {type: 'str', value: 'source'}, value: 'web'},
    {key: {type: 'str', value: 'priority'}, value: 'high'},
    {key: {type: 'str', value: 'updated_at'}, value: 'saved-source-time'},
    {key: {type: 'int', value: 1}, value: 'numeric'},
    {key: {type: 'str', value: '1'}, value: 'textual'},
    {key: {type: 'str', value: 'nested'}, value: {branch: 'main', flags: ['x']}},
    {key: {type: 'str', value: 'values'}, value: ['one', {enabled: true}]},
  ], body_html: '<p>本文</p>'
});
const items = elements['detail-metadata'].children.map(item => ({
  label: item.children[0].textContent,
  value: item.children[1].textContent,
  className: item.className
}));
process.stdout.write(JSON.stringify({items, heading: elements['detail-state'].textContent}));
"""
    )
    assert result["heading"] == "inbox"
    assert [item["label"] for item in result["items"]] == [
        "target_repo",
        "source",
        "priority",
        "updated_at",
        "int: 1",
        "1",
        "nested",
        "values",
    ]
    assert [item["className"] for item in result["items"]] == ["metadata-item"] * 8
    # pyfltr: allow-comment target_repoの値は略称で示し、URLはtitleに置く。
    assert result["items"][0]["value"] == "repo"
    assert result["items"][1]["value"] == "web"
    assert result["items"][2]["value"] == "high"
    assert result["items"][3]["value"] == "saved-source-time"
    assert result["items"][4]["value"] == "numeric"
    assert result["items"][5]["value"] == "textual"
    assert result["items"][6]["value"] == '{\n  "branch": "main",\n  "flags": [\n    "x"\n  ]\n}'
    assert result["items"][7]["value"] == '[\n  "one",\n  {\n    "enabled": true\n  }\n]'
    assert all("[object Object]" not in item["value"] for item in result["items"])


def test_assets_sse_detail_tracks_state_and_discards_stale_response() -> None:
    result = _run_node_ui(
        """
const inbox = {
  kind: 'awi', state: 'inbox', filename: 'entry.md', answered: null,
  content: '移動前本文', body_html: '<p>移動前本文</p>', frontmatter_entries: []
};
const processing = {
  ...inbox, state: 'processing', content: '移動後本文', body_html: '<p>移動後本文</p>'
};
const second = {
  kind: 'awi', state: 'inbox', filename: 'second.md', answered: null,
  content: '別項目本文', body_html: '<p>別項目本文</p>', frontmatter_entries: []
};
displayEntry(inbox);
detailOriginKey = entryKey(inbox);
elements['detail-dialog'].open = true;
entries = [processing];
fetchHandler = async url => ({
  ok: true, status: 200, statusText: 'OK',
  json: async () => ({entry: url.endsWith('/entry.md') ? processing : second})
});
await reloadOpenDetailFromExternalChange();
const moved = {
  state: currentEntry.state,
  content: elements['detail-content'].innerHTML,
  key: detailOriginKey
};

let resolveStale;
let markStaleStarted;
const staleStarted = new Promise(resolve => { markStaleStarted = resolve; });
fetchHandler = async url => {
  if (url.endsWith('/entry.md')) return new Promise(resolve => {
    resolveStale = resolve;
    markStaleStarted();
  });
  return {ok: true, status: 200, statusText: 'OK', json: async () => ({entry: second})};
};
const stale = reloadOpenDetailFromExternalChange();
await staleStarted;
await selectEntry(second, new Element('second-origin', 'BUTTON'));
resolveStale({
  ok: true, status: 200, statusText: 'OK',
  json: async () => ({entry: {...processing, content: '遅延本文', body_html: '<p>遅延本文</p>'}})
});
await stale;
process.stdout.write(JSON.stringify({
  moved,
  final: {filename: currentEntry.filename, content: elements['detail-content'].innerHTML, key: detailOriginKey}
}));
"""
    )
    assert result == {
        "moved": {
            "state": "processing",
            "content": "<p>移動後本文</p>",
            "key": "entry.md",
        },
        "final": {
            "filename": "second.md",
            "content": "<p>別項目本文</p>",
            "key": "second.md",
        },
    }


def test_assets_preserve_external_update_recovery_across_operation_failures() -> None:
    """外部更新後の一般失敗と競合は復旧手順を保ち、単独の権限拒否は再試行できる。"""
    result = _run_node_ui(
        """
async function exercise(kind, status, code, withExternalUpdate) {
  const answering = kind === 'answer';
  let serverEntry = {
    kind: answering ? 'uwi' : 'awi', state: 'inbox',
    filename: answering ? 'question.md' : 'entry.md', answered: answering ? false : null,
    summary: '操作対象', content: '更新前', body_html: '<p>更新前</p>',
    question_type: 'free-form', choices: [], frontmatter_entries: []
  };
  displayEntry(serverEntry);
  detailOriginKey = entryKey(serverEntry);
  openDialog(elements['detail-dialog'], new Element(`${kind}-origin`, 'BUTTON'), elements['detail-dialog-body']);
  if (answering) {
    elements['answer-input'].value = 'ユーザーの回答';
  } else {
    enterEdit();
    elements['edit-content'].value = 'ユーザーの保存本文';
  }
  let resolveMutation;
  let markStarted;
  const started = new Promise(resolve => { markStarted = resolve; });
  fetchHandler = async (url, options) => {
    const isMutation = answering
      ? url.endsWith('/api/entries/answer') && options.method === 'POST'
      : options.method === 'PUT';
    if (isMutation) return new Promise(resolve => {
      resolveMutation = resolve;
      markStarted();
    });
    if (url.includes('/api/entries?')) {
      return {ok: true, status: 200, statusText: 'OK', json: async () => ({entries: [serverEntry], warnings: []})};
    }
    return {ok: true, status: 200, statusText: 'OK', json: async () => ({entry: serverEntry})};
  };
  const pending = answering ? saveAnswer() : saveEntry();
  await started;
  if (withExternalUpdate) {
    serverEntry = {...serverEntry, content: '外部更新後', body_html: '<p>外部更新後</p>'};
    await reloadOpenDetailFromExternalChange();
  }
  const payload = {error: status === 403 ? '権限がありません' : '一般失敗'};
  if (code) payload.code = code;
  resolveMutation({ok: false, status, statusText: 'Error', json: async () => payload});
  await pending;
  const button = elements[answering ? 'save-answer-button' : 'save-entry-button'];
  const input = elements[answering ? 'answer-input' : 'edit-content'];
  const outcome = {
    alert: elements['detail-alert'].textContent,
    disabled: button.disabled,
    input: input.value,
    mode: currentDetailMode()
  };
  closeDetailDialog();
  return outcome;
}

const saveGeneral = await exercise('save', 500, null, true);
const answerGeneral = await exercise('answer', 500, null, true);
const saveConflict = await exercise('save', 409, 'edit_conflict', false);
const answerConflict = await exercise('answer', 409, 'edit_conflict', false);
const savePermission = await exercise('save', 403, null, false);
const answerPermission = await exercise('answer', 403, null, false);
process.stdout.write(JSON.stringify({
  saveGeneral, answerGeneral, saveConflict, answerConflict, savePermission, answerPermission
}));
"""
    )
    for name in ("saveGeneral", "answerGeneral", "saveConflict", "answerConflict"):
        recovery = "コピーして退避" if name.startswith("save") else "書きかけの入力は残ります"
        assert recovery in result[name]["alert"]
        assert result[name]["disabled"] is True
        assert result[name]["mode"] == ("view" if name.startswith("answer") else "edit")
    assert result["saveGeneral"]["alert"].startswith("entry.mdを保存できませんでした。 一般失敗")
    assert result["answerGeneral"]["alert"].startswith("question.mdへ回答できませんでした。 一般失敗")
    for name in ("saveGeneral", "answerGeneral", "saveConflict", "answerConflict"):
        assert result[name]["alert"].endswith(" ［WI / node-test / /notes］")
    assert result["saveGeneral"]["input"] == "ユーザーの保存本文"
    assert result["answerGeneral"]["input"] == "ユーザーの回答"
    assert result["savePermission"] == {
        "alert": "entry.mdを保存できませんでした。 権限がありません ［WI / node-test / /notes］",
        "disabled": False,
        "input": "ユーザーの保存本文",
        "mode": "edit",
    }
    assert result["answerPermission"] == {
        "alert": "question.mdへ回答できませんでした。 権限がありません ［WI / node-test / /notes］",
        "disabled": False,
        "input": "ユーザーの回答",
        "mode": "view",
    }
