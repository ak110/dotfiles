import pathlib

import pytest

from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import config, state
from agent_toolkit._atk.wi import uwi
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_support import _disable_wi_git, _run_node_ui


@pytest.mark.asyncio
async def test_waiting_api_selects_active_questions_across_pages_and_repos(tmp_path: pathlib.Path) -> None:
    names = [f"20200101-000000-{index:03d}.md" for index in range(301)]
    for index, name in enumerate(names):
        wi_entry_files.write_uwi(
            tmp_path,
            name,
            state=("inbox", "processing", "hold")[index % 3],
            target_repo=f"github.com/example/repo-{index % 2}",
        )
    wi_entry_files.write_uwi(tmp_path, "answered.md", answer="保存済み")
    wi_entry_files.write_uwi(tmp_path, "adopted.md", state="adopted")
    wi_entry_files.write_uwi(tmp_path, "rejected.md", state="rejected")
    wi_entry_files.write_uwi(tmp_path, "report.md")
    report = wi_entry_files.entry_path(tmp_path, "report.md")
    report.write_text(
        report.read_text(encoding="utf-8").replace("type: uwi", "type: uwi\nquestion_type: report"), encoding="utf-8"
    )
    wi_entry_files.write_awi(tmp_path, "awi.md")
    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    client = app.test_client()
    first = await client.get("/api/entries?view=waiting&page=1&type=awi&period=2w&status=rejected&q=absent")
    assert first.status_code == 200
    payload = await first.get_json()
    assert [item["filename"] for item in payload["entries"]] == names[:300]
    assert payload["pagination"] == {"page": 1, "page_size": 300, "page_count": 2, "total_count": 303}
    second = await (await client.get("/api/entries?view=waiting&page=2")).get_json()
    assert [item["filename"] for item in second["entries"]] == [names[300], "answered.md", "report.md"]
    assert second["entries"][1]["answered"] is True
    assert [(item["answered"], item["report"]) for item in second["entries"][1:]] == [(True, False), (None, True)]
    limited = await (await client.get("/api/entries?view=waiting&target_repo=github.com/example/repo-1")).get_json()
    assert [item["filename"] for item in limited["entries"]] == names[1::2]
    path = wi_entry_files.entry_path(tmp_path, names[0])
    path.write_text(path.read_text(encoding="utf-8") + uwi.ANSWER_MARKER + "\n回答\n", encoding="utf-8")
    wi_entry_files.entry_path(tmp_path, names[1]).unlink()
    moved = wi_entry_files.entry_path(tmp_path, names[2])
    moved.write_text(moved.read_text(encoding="utf-8").replace("state: hold", "state: adopted"), encoding="utf-8")
    updated = await (await client.get("/api/entries?view=waiting")).get_json()
    assert [item["filename"] for item in updated["entries"]] == [names[0], *names[3:], "answered.md", "report.md"]
    invalid = await client.get("/api/entries?view=unknown")
    assert invalid.status_code == 400


@pytest.mark.asyncio
async def test_waiting_answer_api_keeps_dependent_awi_held(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_wi_git(monkeypatch)
    wi_entry_files.write_uwi(tmp_path, "held.md", state="hold")
    path = wi_entry_files.entry_path(tmp_path, "held.md")
    content = path.read_text(encoding="utf-8") + uwi.ANSWER_MARKER + "\n"
    path.write_text(content, encoding="utf-8")
    dependent = wi_entry_files.write_awi(tmp_path, "dependent.md", state="hold", depends_on=("held.md",))
    before = dependent.read_text(encoding="utf-8")
    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    client = app.test_client()
    response = await client.post(
        "/api/entries/answer",
        json={"filename": "held.md", "state": "hold", "answer": "この方針で進める", "expected_content": content},
    )
    assert response.status_code == 200
    payload = await response.get_json()
    assert (payload["changed"], payload["state"]) == (True, "hold")
    assert payload["entry"] == (await (await client.get("/api/entries/held.md")).get_json())["entry"]
    assert path.read_text(encoding="utf-8").endswith(uwi.ANSWER_MARKER + "\nこの方針で進める\n")
    remaining = await (await client.get("/api/entries?view=waiting&page=1")).get_json()
    assert [(item["filename"], item["answered"]) for item in remaining["entries"]] == [("held.md", True)]
    assert remaining["pagination"]["total_count"] == 1
    assert dependent.read_text(encoding="utf-8") == before


def test_waiting_controls_preserve_search_and_move_only_by_next() -> None:
    """選択は未送信、失敗・二重クリックは同じ入力を保ち、保存しても移らず、「次へ」だけが隣へ移る。  pyfltr: allow-comment"""
    result = _run_node_ui("""
bindEvents();
elements['search-input'].value = '検索入力';
elements['state-filter'].value = 'hold';
replaceOptions(elements['target-filter'], ['example/search'], 'all', repositoryOptionNames);
elements['target-filter'].value = 'example/search';
setDisplayMode('waiting');
const query = buildQuery().toString();
const first = {kind: 'uwi', state: 'hold', filename: 'a.md', important: true, answered: false,
  content: '原文a', frontmatter_entries: [], question_type: 'yes-no', answer: ''};
const last = {...first, filename: 'z.md', important: false, content: '原文z'};
entries = [first, last];
pagination.total_count = 2;
displayEntry(first);
openDetailDialog(null);
elements['answer-choices'].children[0].listeners.click();
const selected = {value: elements['answer-input'].value, calls: fetchCalls.length};
let release;
let fail = true;
fetchHandler = async (url, options) => {
  if (options.method === 'POST') {
    await new Promise(resolve => { release = resolve; });
    return {ok: !fail, status: fail ? 409 : 200, json: async () => fail
      ? {error: '保存失敗', code: 'lock_conflict'} : {changed: true, state: 'hold',
        entry: {...first, content: '保存後', answered: true, answer: 'はい'}}};
  }
  if (url.endsWith('/z.md')) return {ok: true, json: async () => ({entry: last})};
  return {ok: true, json: async () => ({entries: [first, last], warnings: [],
    pagination: {page: 1, page_size: 100, page_count: 1, total_count: 2}})};
};
const saving = saveAnswer();
await Promise.resolve(); await Promise.resolve();
await saveAnswer();
release(); await saving;
const failed = {filename: currentEntry.filename, input: elements['answer-input'].value,
  posts: fetchCalls.filter(call => call.options.method === 'POST').length};
fail = false;
const success = saveAnswer();
await Promise.resolve(); await Promise.resolve();
release(); await success;
const shown = () => ({filename: currentEntry.filename, input: elements['answer-input'].value,
  open: elements['detail-dialog'].open, progress: elements['waiting-progress'].textContent,
  disabled: ['waiting-previous-button', 'waiting-next-button'].map(id => elements[id].disabled)});
const saved = shown();
await moveWaiting(1);
const moved = shown();
setDisplayMode('search');
process.stdout.write(JSON.stringify({query, selected, failed, saved, moved,
  search: buildQuery().toString(),
  bodies: fetchCalls.filter(call => call.options.method === 'POST').map(call => JSON.parse(call.options.body))}));
""")
    assert result["query"] == "view=waiting&page=1"
    assert result["selected"] == {"value": "はい", "calls": 0}
    assert result["failed"] == {"filename": "a.md", "input": "はい", "posts": 1}
    assert result["saved"] == {
        "filename": "a.md",
        "input": "はい",
        "open": True,
        "progress": "判断待ち 1 / 2件",
        "disabled": [True, False],
    }
    assert result["moved"] == {
        "filename": "z.md",
        "input": "",
        "open": True,
        "progress": "判断待ち 2 / 2件",
        "disabled": [False, True],
    }
    assert "q=%E6%A4%9C%E7%B4%A2%E5%85%A5%E5%8A%9B" in result["search"]
    assert "status=hold" in result["search"]
    assert "target_repo=example%2Fsearch" in result["search"]
    assert result["bodies"] == [
        {"filename": "a.md", "state": "hold", "answer": "はい", "expected_content": "原文a"},
        {"filename": "a.md", "state": "hold", "answer": "はい", "expected_content": "原文a"},
    ]


def test_report_detail_confirms_with_adopt_and_stays_open_in_waiting() -> None:
    result = _run_node_ui("""
bindEvents();
const report = {kind: 'uwi', state: 'hold', filename: 'a.md', answered: null, report: true,
  content: '原文a', frontmatter_entries: [], question_type: 'report', answer: ''};
const next = {kind: 'uwi', state: 'inbox', filename: 'z.md', answered: false, report: false,
  content: '原文z', frontmatter_entries: [], question_type: 'yes-no', answer: ''};
const controls = () => Object.fromEntries(['answer-row', 'save-answer-button', 'confirm-report-button',
  'waiting-navigation', 'adopt-button'].map(id => [id, elements[id].hidden]));
displayEntry(report);
openDetailDialog(null);
const normal = {...controls(), label: elements['answer-panel'].getAttribute('aria-label')};
let confirmed = false;
fetchHandler = async (url, options) => {
  if (options.method === 'POST') {
    confirmed = true;
    return {ok: true, json: async () => ({changed: true})};
  }
  if (url.endsWith('/z.md')) return {ok: true, json: async () => ({entry: next})};
  if (url.endsWith('/a.md')) {
    return {ok: true, json: async () => ({entry: confirmed ? {...report, state: 'adopted', content: '採用後'} : report})};
  }
  return {ok: true, json: async () => ({entries: [next], warnings: [],
    pagination: {page: 1, page_size: 100, page_count: 1, total_count: 1}})};
};
setDisplayMode('waiting');
entries = [report, next];
pagination.total_count = 2;
await selectEntry(report);
const waiting = controls();
await confirmReport();
const posts = fetchCalls.filter(call => call.options.method === 'POST')
  .map(call => ({url: call.url, body: JSON.parse(call.options.body)}));
const stayed = {filename: currentEntry.filename, state: currentEntry.state, open: elements['detail-dialog'].open,
  confirm: elements['confirm-report-button'].hidden, next: elements['waiting-next-button'].disabled};
await moveWaiting(1);
const moved = {filename: currentEntry.filename, answerRow: elements['answer-row'].hidden};
process.stdout.write(JSON.stringify({normal, waiting, posts, stayed, moved}));
""")
    controls = {"answer-row": True, "save-answer-button": True, "confirm-report-button": False, "adopt-button": True}
    assert result["normal"] == {**controls, "waiting-navigation": True, "label": "報告の確認"}
    assert result["waiting"] == {**controls, "waiting-navigation": False}
    assert result["posts"] == [{"url": "/atk/api/entries/adopt", "body": {"filenames": ["a.md"], "state": "hold"}}]
    assert result["stayed"] == {"filename": "a.md", "state": "adopted", "open": True, "confirm": True, "next": False}
    assert result["moved"] == {"filename": "z.md", "answerRow": False}


@pytest.mark.parametrize("code", ["edit_conflict", "sync_incomplete"])
def test_waiting_failure_preserves_input_and_current_item(code: str) -> None:
    """競合とローカル保存後のcommit失敗は入力を保ち、次の項目へ送らない。"""
    result = _run_node_ui(
        """
setDisplayMode('waiting');
const moveButtonsEnabled = () => !elements['waiting-next-button'].disabled;
entries = [{filename: 'a.md'}, {filename: 'z.md'}];
displayEntry({kind: 'uwi', state: 'processing', filename: 'a.md', important: false, answered: false,
  content: '原文', frontmatter_entries: [], question_type: 'free-form', answer: ''});
openDetailDialog(null);
detailOriginKey = 'a.md';
elements['answer-input'].value = '入力中';
fetchHandler = async (url, options) => {
  if (options.method === 'POST') {
    return {ok: false, status: 409, json: async () => ({error: '保存失敗', code: CODE})};
  }
  if (url.endsWith('/a.md')) {
    return {ok: true, json: async () => ({entry: CODE === 'sync_incomplete'
      ? {...currentEntry, content: '保存後', answered: true, answer: '入力中'}
      : {...currentEntry, content: '外部からの更新'}})};
  }
  if (url.includes('/api/entries?')) {
    return {ok: true, json: async () => ({entries, warnings: [],
      pagination: {page: 1, page_size: 100, page_count: 1, total_count: 2}})};
  }
  throw new Error('隣の項目は取得しない');
};
await saveAnswer();
process.stdout.write(JSON.stringify({filename: currentEntry.filename, input: elements['answer-input'].value,
  open: elements['detail-dialog'].open, disabled: elements['save-answer-button'].disabled,
  movable: moveButtonsEnabled(), details: fetchCalls.filter(call => call.url.endsWith('.md')).length}));
""".replace("CODE", repr(code))
    )
    assert result == {
        "filename": "a.md",
        "input": "入力中",
        "open": True,
        # commitだけ失敗した回答は保存済みなので、続けて直せる。  pyfltr: allow-comment
        "disabled": code == "edit_conflict",
        "movable": True,
        "details": 1,
    }


def test_waiting_next_ignores_stale_list_and_missing_neighbor() -> None:
    result = _run_node_ui("""
setDisplayMode('waiting');
const entry = name => ({kind: 'uwi', state: 'inbox', filename: name, important: false, answered: false,
  content: name, frontmatter_entries: [], question_type: 'free-form', answer: ''});
const first = entry('a.md');
displayEntry(first); openDetailDialog(null);
let oldList;
fetchHandler = async () => new Promise(resolve => { oldList = resolve; });
currentPage = 2;
const stale = loadEntries();
currentPage = 1;
fetchHandler = async url => {
  if (url.endsWith('/b.md')) return {ok: false, status: 404, json: async () => ({error: '消失'})};
  if (url.endsWith('/c.md')) return {ok: true, json: async () => ({entry: {...entry('c.md'), answered: true}})};
  return {ok: true, json: async () => ({entries: ['a.md', 'b.md', 'c.md', 'z.md'].map(entry),
    warnings: [], pagination: {page: 1, page_size: 100, page_count: 1, total_count: 4}})};
};
await moveWaiting(1);
oldList({ok: true, json: async () => ({entries: [first], warnings: [],
  pagination: {page: 1, page_size: 100, page_count: 1, total_count: 1}})});
await stale;
process.stdout.write(JSON.stringify({filename: currentEntry.filename, keys: entries.map(item => item.filename),
  pending: userListOperationPending || listRequestPending}));
""")
    assert result == {"filename": "c.md", "keys": ["a.md", "b.md", "c.md", "z.md"], "pending": False}


@pytest.mark.parametrize("change", ["answered", "moved"])
def test_waiting_external_change_keeps_typed_answer_and_allows_move(change: str) -> None:
    result = _run_node_ui(
        """
setDisplayMode('waiting');
const first = {kind: 'uwi', state: 'hold', filename: 'a.md', important: false, answered: false,
  content: '原文', frontmatter_entries: [], question_type: 'free-form', answer: ''};
entries = [first, {...first, filename: 'z.md'}];
fetchHandler = async () => ({ok: true, json: async () => ({entry: first})});
await selectEntry(first);
elements['answer-input'].value = '編集中';
fetchHandler = async () => ({ok: true, json: async () => ({entry: {...first, content: '外部本文',
  state: CHANGE === 'moved' ? 'adopted' : 'hold', answered: CHANGE === 'answered', answer: '他の回答'}})});
await reloadOpenDetailFromExternalChange();
process.stdout.write(JSON.stringify({filename: currentEntry.filename, input: elements['answer-input'].value,
  open: elements['detail-dialog'].open, hidden: elements['answer-panel'].hidden,
  disabled: elements['save-answer-button'].disabled, next: elements['waiting-next-button'].disabled}));
""".replace("CHANGE", repr(change))
    )
    assert result == {"filename": "a.md", "input": "編集中", "open": True, "hidden": False, "disabled": True, "next": False}


@pytest.mark.parametrize("mode", ["waiting", "normal", "search"])
@pytest.mark.parametrize("typed", ["", "編集中"])
def test_external_deletion_keeps_waiting_detail_until_explicit_move(mode: str, typed: str) -> None:
    result = _run_node_ui(
        """
setDisplayMode(MODE);
const first = {kind: 'uwi', state: 'hold', filename: 'a.md', important: false, answered: false,
  content: '質問の原文', frontmatter_entries: [], question_type: 'free-form', answer: ''};
const next = {...first, filename: 'z.md', content: '次の質問'};
entries = [first, next];
fetchHandler = async () => ({ok: true, json: async () => ({entry: first})});
await selectEntry(first);
elements['answer-input'].value = TYPED;
fetchHandler = async () => ({ok: false, status: 404, json: async () => ({error: '消失'})});
await reloadOpenDetailFromExternalChange();
const before = {filename: currentEntry?.filename || null, content: currentEntry?.content || null,
  input: elements['answer-input'].value, open: elements['detail-dialog'].open,
  saveDisabled: elements['save-answer-button'].disabled, nextDisabled: elements['waiting-next-button'].disabled};
const beforeMoveRequests = fetchCalls.length;
if (MODE === 'waiting') {
  await saveAnswer();
  fetchHandler = async url => ({ok: true, json: async () => url.endsWith('/z.md')
    ? {entry: next} : {entries: [next], warnings: [],
      pagination: {page: 1, page_size: 100, page_count: 1, total_count: 1}}});
  await moveWaiting(1);
}
process.stdout.write(JSON.stringify({before, beforeMoveRequests,
  mutations: fetchCalls.filter(call => call.options.method === 'POST' || call.options.method === 'PUT').length,
  after: {filename: currentEntry?.filename || null, input: elements['answer-input'].value,
    open: elements['detail-dialog'].open}}));
""".replace("MODE", repr(mode)).replace("TYPED", repr(typed))
    )
    assert result["beforeMoveRequests"] == 2
    assert result["mutations"] == 0
    if mode == "waiting":
        assert result["before"] == {
            "filename": "a.md",
            "content": "質問の原文",
            "input": typed,
            "open": True,
            "saveDisabled": True,
            "nextDisabled": False,
        }
        assert result["after"] == {"filename": "z.md", "input": "", "open": True}
    else:
        assert result["before"]["filename"] is None
        assert result["before"]["open"] is False
        assert result["after"]["filename"] is None
        assert result["after"]["open"] is False
