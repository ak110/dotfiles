import re

from agent_toolkit._atk.serve import assets
from agent_toolkit._atk.wi import constants as _wi_constants
from agent_toolkit._testing.serve_support import _run_node_ui


def test_assets_are_self_contained() -> None:
    # test-copy-contract: WI資産内への絶対HTTP/HTTPS URLの混入を検出し、外部配信元の追加を防ぐ。
    """WI資産は外部配信元から取得しない。本文の安全表示は実ブラウザー試験で検証する。"""
    combined = (
        assets.HTML
        + assets.CSS
        + "".join(content for name, content in assets.SCRIPTS.items() if name == "wi.js" or name.startswith("wi_"))
    )
    assert "https://" not in combined
    assert "http://" not in combined.replace("http://www.w3.org/2000/svg", "")


def test_assets_global_error_does_not_restore_refresh_after_user_focus_move() -> None:
    """同期中の消去後にエンドユーザーが別の入力へ移動した場合は、そのフォーカスを維持する。"""
    result = _run_node_ui(
        """
bindEvents();
let releaseSync;
const syncBlocked = new Promise(resolve => { releaseSync = resolve; });
fetchHandler = async url => {
  if (url.endsWith('/api/sync')) await syncBlocked;
  return {ok: true, status: 200, statusText: 'OK', json: async () => ({entries: [], warnings: [], repos: []})};
};
const synchronization = elements['refresh-button'].listeners.click();
await Promise.resolve();
setGlobalError('同期中の外部更新失敗');
elements['operation-notice-close-button'].focus();
elements['operation-notice-close-button'].listeners.click();
elements['search-input'].focus();
releaseSync();
await synchronization;
process.stdout.write(JSON.stringify({focused, hidden: elements['operation-notice'].hidden}));
"""
    )
    assert result == {"focused": "search-input", "hidden": True}


def test_assets_render_three_contextual_empty_states() -> None:
    result = _run_node_ui(
        """
entries = [];
renderEmptyState();
const activeState = () => ({
  message: elements['empty-state-message'].textContent,
  allStates: !elements['empty-all-states-button'].hidden,
  allPeriods: !elements['empty-all-periods-button'].hidden
});
const active = activeState();
setDisplayMode('search');
elements['state-filter'].value = 'active';
elements['period-filter'].value = '2w';
renderEmptyState();
const recentActive = activeState();
elements['search-input'].value = 'none';
renderEmptyState();
const filtered = {
  message: elements['empty-state-message'].textContent,
  clear: !elements['empty-clear-button'].hidden
};
elements['search-input'].value = '';
elements['state-filter'].value = 'all';
elements['period-filter'].value = '2w';
renderEmptyState();
const recent = {
  message: elements['empty-state-message'].textContent,
  create: !elements['empty-create-button'].hidden,
  allPeriods: !elements['empty-all-periods-button'].hidden
};
elements['period-filter'].value = 'all';
renderEmptyState();
const all = {
  message: elements['empty-state-message'].textContent,
  create: !elements['empty-create-button'].hidden,
  allPeriods: !elements['empty-all-periods-button'].hidden
};
process.stdout.write(JSON.stringify({active, recentActive, filtered, recent, all}));
"""
    )
    assert result == {
        "active": {"message": "対応中の項目はありません。", "allStates": True, "allPeriods": False},
        "recentActive": {"message": "直近2週間に作成された対応中の項目はありません。", "allStates": True, "allPeriods": True},
        "filtered": {"message": "条件に一致する項目はありません。", "clear": True},
        "recent": {"message": "直近2週間に作成された項目はありません。", "create": False, "allPeriods": True},
        "all": {"message": "項目はまだありません。", "create": True, "allPeriods": False},
    }


def test_assets_offer_hold_and_rejected_actions_and_preserve_implicit_resolution() -> None:
    result = _run_node_ui(
        """
const base = {
  kind: 'awi', filename: 'entry.md', answered: null, summary: '対象', target_repo: 'example/repo',
  content: '本文', body_html: '<p>本文</p>', frontmatter_entries: []
};
const visibility = {};
for (const state of ['hold', 'rejected', 'processing']) {
  displayEntry({...base, state});
  visibility[state] = {
    edit: !elements['edit-button'].hidden,
    adopt: !elements['adopt-button'].hidden,
    reject: !elements['reject-button'].hidden,
    remove: !elements['delete-button'].hidden,
    unhold: !elements['unhold-button'].hidden,
    returnToInbox: !elements['return-to-inbox-button'].hidden
  };
}
const sent = {};
fetchHandler = async () => ({
  ok: true, status: 200, statusText: 'OK', json: async () => ({entries: [], warnings: []})
});
for (const [action, state] of [
  ['adopt', 'inbox'], ['adopt', 'processing'], ['adopt', 'hold'],
  ['reject', 'inbox'], ['reject', 'processing'], ['reject', 'hold'], ['return-to-inbox', 'processing']
]) {
  displayEntry({...base, state});
  fetchCalls.length = 0;
  await transitionDetail(action);
  const call = fetchCalls.find(item => item.url.endsWith(`/api/entries/${action}`));
  sent[`${action}-${state}`] = JSON.parse(call.options.body);
}
process.stdout.write(JSON.stringify({visibility, sent}));
"""
    )
    assert result == {
        "visibility": {
            "hold": {
                "edit": True,
                "adopt": True,
                "reject": True,
                "remove": True,
                "unhold": True,
                "returnToInbox": False,
            },
            "rejected": {
                "edit": True,
                "adopt": False,
                "reject": False,
                "remove": True,
                "unhold": False,
                "returnToInbox": True,
            },
            # 処理中の項目も詳細から直接inboxへ戻せる（暗黙解決に任せ、stateを送らない）。  # pyfltr: allow-comment
            "processing": {
                "edit": True,
                "adopt": True,
                "reject": True,
                "remove": True,
                "unhold": False,
                "returnToInbox": True,
            },
        },
        "sent": {
            "adopt-inbox": {"filenames": ["entry.md"], "expected_content": "本文"},
            "adopt-processing": {"filenames": ["entry.md"], "expected_content": "本文"},
            "adopt-hold": {"filenames": ["entry.md"], "state": "hold", "expected_content": "本文"},
            "reject-inbox": {"filenames": ["entry.md"], "expected_content": "本文"},
            "reject-processing": {"filenames": ["entry.md"], "expected_content": "本文"},
            "reject-hold": {"filenames": ["entry.md"], "state": "hold", "expected_content": "本文"},
            "return-to-inbox-processing": {"filenames": ["entry.md"]},
        },
    }


def test_assets_decision_note_is_shown_only_in_adopt_and_reject_modes() -> None:
    result = _run_node_ui(
        """
const entry = {
  kind: 'awi', state: 'inbox', filename: 'entry.md', answered: null, summary: '対象', target_repo: 'example/repo',
  content: '本文', body_html: '<p>本文</p>', frontmatter_entries: []
};
fetchHandler = async () => ({
  ok: true, status: 200, statusText: 'OK', json: async () => ({entries: [], warnings: []})
});
displayEntry(entry);
const view = {
  panel: !elements['decision-panel'].hidden,
  adopt: !elements['adopt-button'].hidden,
  confirmAdopt: !elements['confirm-adopt-button'].hidden
};
const modes = {};
const sent = {};
for (const action of ['adopt', 'reject']) {
  displayEntry(entry);
  enterDecision(action);
  modes[action] = {
    panel: !elements['decision-panel'].hidden,
    heading: elements['decision-heading'].textContent,
    focused: globalThis.focused,
    confirm: !elements[`confirm-${action}-button`].hidden,
    otherButtons: ['adopt-button', 'reject-button', 'hold-button', 'edit-button', 'delete-button',
      'user-comment-button'].filter(id => !elements[id].hidden)
  };
  elements['decision-note'].value = `  ${action}のメモ  `;
  fetchCalls.length = 0;
  await transitionDetail(action);
  const call = fetchCalls.find(item => item.url.endsWith(`/api/entries/${action}`));
  sent[action] = JSON.parse(call.options.body);
}
process.stdout.write(JSON.stringify({view, modes, sent}));
"""
    )
    assert result == {
        "view": {"panel": False, "adopt": True, "confirmAdopt": False},
        "modes": {
            "adopt": {"panel": True, "heading": "採用", "focused": "decision-note", "confirm": True, "otherButtons": []},
            "reject": {"panel": True, "heading": "却下", "focused": "decision-note", "confirm": True, "otherButtons": []},
        },
        "sent": {
            "adopt": {"filenames": ["entry.md"], "note": "adoptのメモ", "expected_content": "本文"},
            "reject": {"filenames": ["entry.md"], "note": "rejectのメモ", "expected_content": "本文"},
        },
    }


def test_assets_sse_detail_tracks_state_changes_by_filename_and_closes_deleted_entry() -> None:
    result = _run_node_ui(
        """
const processing = {
  kind: 'awi', state: 'processing', filename: 'same.md', answered: null,
  summary: '処理中', content: '処理中本文', body_html: '<p>処理中本文</p>', frontmatter_entries: []
};
const inbox = {
  ...processing, state: 'inbox', summary: '未処理', content: '未処理本文', body_html: '<p>未処理本文</p>'
};
displayEntry(processing);
detailOriginKey = entryKey(processing);
elements['detail-dialog'].open = true;
entries = [processing];
const exactRequests = [];
fetchHandler = async url => {
  exactRequests.push(url);
  return {ok: true, status: 200, statusText: 'OK', json: async () => ({entry: processing})};
};
await reloadOpenDetailFromExternalChange();
const exact = {
  state: currentEntry.state,
  content: elements['detail-content'].innerHTML,
  requests: exactRequests
};

const changedRequests = [];
entries = [inbox];
fetchHandler = async url => {
  changedRequests.push(url);
  return {ok: true, status: 200, statusText: 'OK', json: async () => ({entry: inbox})};
};
await reloadOpenDetailFromExternalChange();
const stateChange = {
  state: currentEntry.state, key: detailOriginKey, open: elements['detail-dialog'].open, requests: changedRequests
};

const deletedRequests = [];
entries = [];
fetchHandler = async url => {
  deletedRequests.push(url);
  return {ok: false, status: 404, statusText: 'Not Found', json: async () => ({error: 'not found'})};
};
await reloadOpenDetailFromExternalChange();
process.stdout.write(JSON.stringify({
  exact,
  stateChange,
  deleted: {
    detailOpen: elements['detail-dialog'].open,
    currentEntryIsNull: currentEntry === null,
    error: elements['operation-notice-message'].textContent,
    requests: deletedRequests
  }
}));
"""
    )
    assert result == {
        "exact": {
            "state": "processing",
            "content": "<p>処理中本文</p>",
            "requests": ["/atk/api/entries/same.md"],
        },
        "stateChange": {
            "state": "inbox",
            "key": "same.md",
            "open": True,
            "requests": ["/atk/api/entries/same.md"],
        },
        "deleted": {
            "detailOpen": False,
            "currentEntryIsNull": True,
            "error": "same.mdは削除されたため表示できません。",
            "requests": ["/atk/api/entries/same.md"],
        },
    }


def test_pending_helper_locks_inputs_rejects_reentry_and_keeps_close_enabled() -> None:
    result = _run_node_ui(
        """
let release;
let calls = 0;
const waiting = new Promise(resolve => { release = resolve; });
const saveButton = elements['save-entry-button'];
saveButton.textContent = '保存';
const first = runPending('save', {
  container: elements['detail-shell'],
  button: saveButton
}, async () => { calls += 1; return waiting; });
await Promise.resolve();
const during = {
  inputDisabled: elements['edit-content'].disabled,
  submitDisabled: elements['save-entry-button'].disabled,
  submitAriaDisabled: saveButton.getAttribute('aria-disabled'),
  closeDisabled: elements['detail-close-button'].disabled,
  label: saveButton.textContent,
  spinner: saveButton.getAttribute('aria-busy') === 'true',
  busy: elements['detail-shell'].attributes['aria-busy']
};
const second = await runPending('save', {
  container: elements['detail-shell'],
  button: saveButton
}, async () => { calls += 1; });
release('done');
await first;
let failureCaught = false;
try {
  await runPending('create', {
    container: elements['create-form'],
    button: elements['create-submit-button']
  }, async () => { throw new Error('失敗'); });
} catch (error) {
  failureCaught = error.message === '失敗';
}
process.stdout.write(JSON.stringify({
  during,
  secondIsUndefined: second === undefined,
  calls,
  failureCaught,
  failureRestored: !elements['create-content'].disabled &&
    elements['create-form'].attributes['aria-busy'] === 'false',
  after: {
    inputDisabled: elements['edit-content'].disabled,
    submitDisabled: elements['save-entry-button'].disabled,
    submitAriaDisabled: saveButton.getAttribute('aria-disabled'),
    label: saveButton.textContent,
    spinner: saveButton.getAttribute('aria-busy') === 'true',
    busy: elements['detail-shell'].attributes['aria-busy']
  }
}));
"""
    )
    assert result == {
        "during": {
            "inputDisabled": True,
            "submitDisabled": False,
            "submitAriaDisabled": "true",
            "closeDisabled": False,
            "label": "保存",
            "spinner": True,
            "busy": "true",
        },
        "secondIsUndefined": True,
        "calls": 1,
        "failureCaught": True,
        "failureRestored": True,
        "after": {
            "inputDisabled": False,
            "submitDisabled": False,
            "submitAriaDisabled": None,
            "label": "保存",
            "spinner": False,
            "busy": "false",
        },
    }


def test_assets_preserve_user_announcement_across_user_and_sse_request_orders() -> None:
    result = _run_node_ui(
        """
async function runCase(startOrder) {
  const resolvers = {};
  let currentKind = '';
  fetchHandler = async url => new Promise(resolve => {
    resolvers[currentKind] = {resolve, url};
  });
  elements['result-status'].textContent = '変更前の通知';
  const requests = {};
  for (const kind of startOrder) {
    currentKind = kind;
    requests[kind] = loadEntries({announce: kind === 'user'});
    await Promise.resolve();
  }
  if (Object.keys(resolvers).length !== 1) throw new Error('同じ一覧の取得を同時に送らない');
  for (const kind of startOrder) {
    // 後の取得は、先の応答に相乗りせず、先の応答の後に始まる。  // pyfltr: allow-comment
    while (!resolvers[kind]) await new Promise(resolve => setImmediate(resolve));
    resolvers[kind].resolve({
      ok: true, status: 200, statusText: 'OK',
      json: async () => ({
        entries: [{kind: 'awi', state: 'inbox', filename: `${kind}.md`, summary: kind}],
        warnings: []
      })
    });
  }
  await Promise.all(Object.values(requests));
  return {
    status: elements['result-status'].textContent,
    rows: entries.map(entry => entry.filename),
    urls: Object.fromEntries(Object.entries(resolvers).map(([kind, item]) => [kind, item.url]))
  };
}

const userThenSse = await runCase(['user', 'sse']);
const sseThenUser = await runCase(['sse', 'user']);

elements['result-status'].textContent = 'SSE前の通知';
fetchHandler = async () => ({
  ok: true, status: 200, statusText: 'OK',
  json: async () => ({entries: [], warnings: []})
});
await loadEntries({announce: false});
process.stdout.write(JSON.stringify({
  cases: [userThenSse, sseThenUser],
  sseOnlyStatus: elements['result-status'].textContent
}));
"""
    )
    assert [case["status"] for case in result["cases"]] == ["1件を表示"] * 2
    assert result["cases"][0]["rows"] == ["sse.md"]
    assert result["cases"][1]["rows"] == ["user.md"]
    assert result["sseOnlyStatus"] == "SSE前の通知"


def test_assets_state_sets_match_python_states() -> None:
    labels = re.search(r"const STATE_LABELS = \{(.*?)\n\};", assets.SCRIPTS["wi_state.js"], re.DOTALL)
    assert labels is not None
    assert set(_wi_constants.WI_STATES) <= set(re.findall(r"(\w+):", labels.group(1)))

    deletable = re.search(r"const DELETABLE_STATES = new Set\(\[(.*?)\]\);", assets.SCRIPTS["wi_state.js"])
    assert deletable is not None
    assert set(re.findall(r"'(\w+)'", deletable.group(1))) == set(_wi_constants.WI_STATES)

    processable = re.search(r"const PROCESSABLE_STATES = new Set\(\[(.*?)\]\);", assets.SCRIPTS["wi_state.js"])
    assert processable is not None
    assert set(re.findall(r"'(\w+)'", processable.group(1))) == set(_wi_constants.WI_PROCESSABLE_STATES)
