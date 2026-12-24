import contextlib
import html.parser
import json
import pathlib
import re
import subprocess
import threading
import types
import typing

import pytest
import quart
import quart.testing.app

from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import assets, config, state, wi_operations
from agent_toolkit._atk.serve import cli as serve
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._testing import isolation, wi_entry_files

# UI検証で起動する`node`は、CIの実行環境ではmiseのshimとして提供され、バージョンと信頼設定の解決に
# 実行環境のホーム・設定ディレクトリを参照する。conftestが適用する隔離（`agent_toolkit._testing.isolation`）が差し替えた環境を
# そのまま渡すとこの解決が失敗するため、Nodeを起動する時点で隔離前の値を組み立てて渡す。
_MODULE_IMPORT_RE = re.compile(r"^import\s*\{[^}]*\}\s*from\s*\"[^\"]+\";\n", re.MULTILINE)
_MODULE_EXPORT_RE = re.compile(r"^export (?=(?:async )?function |const |let |class )", re.MULTILINE)


def _module_body(source: str) -> str:
    body = _MODULE_IMPORT_RE.sub("", source)
    assert not re.search(r"^import ", body, re.MULTILINE), "解釈できないimport文が残っている"
    return _MODULE_EXPORT_RE.sub("", body)


class _HtmlDom(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[dict[str, typing.Any]] = []
        self._stack: list[int] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        index = len(self.nodes)
        self.nodes.append({"tag": tag, "attrs": dict(attrs), "children": [], "text": ""})
        if self._stack:
            self.nodes[self._stack[-1]]["children"].append(index)
        if tag not in {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }:
            self._stack.append(index)

    def handle_endtag(self, tag: str) -> None:
        for position in range(len(self._stack) - 1, -1, -1):
            if self.nodes[self._stack[position]]["tag"] == tag:
                del self._stack[position:]
                break

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._stack and self.nodes[self._stack[-1]]["tag"] == "option":
            self.nodes[self._stack[-1]]["text"] += data


def _run_node_ui(scenario: str, *, environment: typing.Mapping[str, str] | None = None) -> dict[str, typing.Any]:
    """WI画面のUI関数を最小DOM上で実行し、シナリオのJSON結果を返す。

    WI画面はESモジュールであり、モジュールの外から内部の関数と変数を参照できない。
    共通モジュールとWI画面の本文を`import`と`export`を除いて1つの関数スコープへ並べ、
    シナリオも同じスコープへ置いて検証対象の関数を直接呼べるようにする。
    画面の登録先の`shell.js`は文書全体のナビゲーションを扱うため読み込まず、登録関数だけを代替する。
    `environment`を指定した呼び出し元は、隔離を避けるために子のNodeへ渡す環境を明示する。
    """
    reference_exports = "closeWiReferences, configureWiReferences, decorateWiReferences, entryPageUrl, linkWiReferences, wiLink"
    executable = (
        "(() => {\n"
        + _module_body(assets.SCRIPTS["common.js"])
        + "\n"
        + _module_body(assets.SCRIPTS["write_request.js"])
        + "\n"
        + _module_body(assets.SCRIPTS["current_read.js"])
        + "\nfunction registerScreen() {}\n"
        + f"const {{{reference_exports}}} = (() => {{\n"
        + _module_body(assets.SCRIPTS["wi_reference.js"])
        + f"\nreturn {{{reference_exports}}};\n}})();\n"
        + "\n".join(
            _module_body(assets.SCRIPTS[name])
            for name in (
                "copy_button.js",
                "drafts.js",
                "wi_state.js",
                "wi_feedback.js",
                "wi_list_render.js",
                "wi_list.js",
            )
        )
        + "\n".join(
            _module_body(assets.SCRIPTS[name])
            for name in (
                "wi_attachments.js",
                "wi_metadata.js",
                "wi_drafts.js",
                "wi_detail.js",
                "wi_detail_view.js",
                "wi_detail_inputs.js",
                "wi_detail_controls.js",
                "wi_waiting.js",
                "wi_mutations.js",
                "wi_create.js",
                "wi_push.js",
                "wi.js",
            )
        )
        + "\nwith (wiState) {\n"
        + "\n(async () => {\n"
        + scenario
        + "\n})().catch(error => { process.stderr.write(String(error.stack || error)); process.exitCode = 1; })"
        + ".finally(() => clearScenarioDeadline());\n"
        + "}\n})();\n"
    )
    dom = _HtmlDom()
    dom.feed(assets.HTML)
    script = f"""
class Element {{
  constructor(id = '', tagName = 'DIV') {{
    this.id = id;
    this.tagName = tagName;
    this.children = [];
    this.dataset = {{}};
    this.attributes = {{}};
    this.listeners = {{}};
    this.registeredListeners = {{}};
    this.parentNode = null;
    this.ownText = '';
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.open = false;
    this.dateTime = '';
    this.innerHTML = '';
    this.className = '';
    this.type = '';
    this.isConnected = true;
    this.classList = {{
      add: (...names) => {{
        const values = new Set(this.className.split(/\\s+/).filter(Boolean));
        names.forEach(name => values.add(name));
        this.className = Array.from(values).join(' ');
      }},
      remove: (...names) => {{
        const values = this.className.split(/\\s+/).filter(name => name && !names.includes(name));
        this.className = values.join(' ');
      }},
      contains: name => this.className.split(/\\s+/).includes(name),
      toggle: (name, force = !this.classList.contains(name)) => {{
        if (force) this.classList.add(name);
        else this.classList.remove(name);
        return force;
      }}
    }};
  }}
  dispatchEvent(event) {{ this.listeners[event.type]?.(event); return true; }}
  // DOMと同じく、子を持つ要素の`textContent`は子孫の文字列を連結し、代入は子を取り除く。
  get textContent() {{ return this.ownText + this.children.map(child => child.textContent).join(''); }}
  set textContent(value) {{
    this.replaceChildren();
    this.ownText = String(value);
  }}
  get selectedOptions() {{ return this.children.filter(option => option.value === this.value); }}
  get firstChild() {{ return this.children[0] ?? null; }}
  get parentElement() {{ return this.parentNode; }}
  get nextSibling() {{
    const siblings = this.parentNode?.children || [];
    return siblings[siblings.indexOf(this) + 1] ?? null;
  }}
  get nextElementSibling() {{ return this.nextSibling; }}
  before(node) {{ this.parentElement?.insertBefore(node, this); }}
  after(node) {{ this.parentElement?.insertBefore(node, this.nextElementSibling); }}
  adopt(child) {{
    if (typeof child.remove === 'function') child.remove();
    child.parentNode = this;
    if (typeof child.setConnected === 'function') child.setConnected(this.isConnected);
  }}
  insertBefore(child, reference) {{
    this.adopt(child);
    const index = reference ? this.children.indexOf(reference) : -1;
    if (index < 0) this.children.push(child);
    else this.children.splice(index, 0, child);
  }}
  remove() {{
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter(child => child !== this);
    this.parentNode = null;
    this.setConnected(false);
  }}
  setConnected(value) {{
    this.isConnected = value;
    this.children.forEach(child => {{ if (typeof child.setConnected === 'function') child.setConnected(value); }});
  }}
  prepend(child) {{ this.insertBefore(child, this.firstChild); }}
  append(...children) {{
    children.forEach(child => {{
      this.adopt(child);
      this.children.push(child);
    }});
  }}
  replaceChildren(...children) {{
    this.children.forEach(child => {{
      child.parentNode = null;
      if (typeof child.setConnected === 'function') child.setConnected(false);
    }});
    this.children = [];
    this.append(...children);
  }}
  contains(node) {{ return this === node || this.children.some(child => child.contains?.(node)); }}
  closest(selector) {{
    if (selector !== 'a' && !selector.startsWith('.')) return null;
    const matched = selector === 'a' ? this.tagName === 'A' : this.classList.contains(selector.slice(1));
    return matched ? this : this.parentElement?.closest(selector) ?? null;
  }}
  setAttribute(name, value) {{ this.attributes[name] = String(value); }}
  getAttribute(name) {{ return this.attributes[name] ?? null; }}
  removeAttribute(name) {{ delete this.attributes[name]; }}
  // DOMと同じく同じイベントへ複数の処理を登録でき、captureの処理を先に呼び、stopImmediatePropagationで以後を止める。
  // 試験は`listeners[name](event)`で発火し、呼んだ処理のうち最後の戻り値を受け取る。
  addEventListener(name, handler, options) {{
    const capture = options === true || Boolean(options?.capture);
    const registered = (this.registeredListeners[name] ??= []);
    if (registered.some(entry => entry.handler === handler && entry.capture === capture)) return;
    registered.push({{handler, capture}});
    this.listeners[name] = (event = {{}}) => {{
      let stopped = false;
      event.preventDefault ??= () => {{ event.defaultPrevented = true; }};
      event.stopPropagation ??= () => {{}};
      const stopImmediate = event.stopImmediatePropagation;
      event.stopImmediatePropagation = () => {{
        stopped = true;
        stopImmediate?.call(event);
      }};
      let result;
      for (const entry of [...registered.filter(item => item.capture), ...registered.filter(item => !item.capture)]) {{
        if (stopped) break;
        result = entry.handler.call(this, event);
      }}
      return result;
    }};
  }}
  removeEventListener(name, handler, options) {{
    const capture = options === true || Boolean(options?.capture);
    const registered = this.registeredListeners[name] ?? [];
    const index = registered.findIndex(entry => entry.handler === handler && entry.capture === capture);
    if (index >= 0) registered.splice(index, 1);
    if (!registered.length) delete this.listeners[name];
  }}
  querySelector(selector) {{ return this.querySelectorAll(selector)[0] ?? null; }}
  querySelectorAll(selector) {{
    const matches = child => selector.split(',').some(part => {{
      const value = part.trim();
      if (value === '[role=status]') return child.getAttribute('role') === 'status';
      if (value.startsWith('[data-update-')) return child.getAttribute(value.slice(1, -1)) !== null;
      if (value === '[role="tooltip"]') return child.getAttribute('role') === 'tooltip';
      if (value === 'dialog[open]') return child.tagName === 'DIALOG' && child.open;
      if (value.startsWith('.')) return child.classList.contains(value.slice(1));
      return child.tagName === value.toUpperCase();
    }});
    return this.children.flatMap(child => [ ...(matches(child) ? [child] : []), ...child.querySelectorAll(selector) ]);
  }}
  scrollIntoView() {{}}
  getBoundingClientRect() {{ return {{ top: 0, bottom: 0 }}; }}
  showModal() {{ this.open = true; }}
  close() {{ this.open = false; }}
  focus() {{
    if (this.disabled) return;
    document.activeElement = this;
    globalThis.focused = this.dataset.key || this.id;
    document.listeners.focusin?.({{target: this}});
  }}
}}
const structure = {json.dumps(dom.nodes)};
const nodes = structure.map(node => {{
  const element = new Element(node.attrs.id || '', node.tag.toUpperCase());
  Object.entries(node.attrs).forEach(([name, value]) => element.setAttribute(name, value ?? ''));
  element.className = node.attrs.class || '';
  element.type = node.attrs.type || '';
  element.value = node.attrs.value || '';
  element.hidden = Object.hasOwn(node.attrs, 'hidden');
  element.disabled = Object.hasOwn(node.attrs, 'disabled');
  element.checked = Object.hasOwn(node.attrs, 'checked');
  element.ownText = node.text;
  Object.entries(node.attrs).filter(([name]) => name.startsWith('data-')).forEach(([name, value]) => {{
    element.dataset[name.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase())] = value ?? '';
  }});
  return element;
}});
structure.forEach((node, index) => nodes[index].append(...node.children.map(child => nodes[child])));
nodes.filter(node => node.tagName === 'SELECT').forEach(select => {{
  const options = select.querySelectorAll('option');
  const chosen = options.find(option => option.getAttribute('selected') !== null) || options[0];
  select.value = chosen ? chosen.getAttribute('value') ?? chosen.textContent : '';
}});
const elements = Object.fromEntries(nodes.filter(node => node.id).map(node => [node.id, node]));
elements['toast'] = elements['operation-notice-message'];
const appHeader = nodes.find(node => node.classList.contains('app-header'));
globalThis.controlGroups = Object.fromEntries(
  Object.entries(elements).map(([id, element]) => [id, element.querySelectorAll('input, select, textarea, button')])
);
globalThis.controlGroups['app-header'] = appHeader.querySelectorAll('input, select, textarea, button');
globalThis.CSS = {{ escape: value => String(value).replace(/[^a-zA-Z0-9_-]/g, char => String.fromCharCode(92) + char) }};
globalThis.NodeFilter = {{ SHOW_TEXT: 4, FILTER_ACCEPT: 1, FILTER_REJECT: 2 }};
globalThis.document = {{
  body: nodes.find(node => node.tagName === 'BODY'),
  activeElement: null,
  listeners: {{}},
  getElementById(id) {{ return elements[id] || null; }},
  addEventListener(name, handler) {{ this.listeners[name] = handler; }},
  createElement(tagName) {{ return new Element('', tagName.toUpperCase()); }},
  createElementNS(namespaceURI, tagName) {{
    const element = this.createElement(tagName);
    element.namespaceURI = namespaceURI;
    return element;
  }},
  createTextNode(text) {{ const node = new Element('', '#TEXT'); node.textContent = text; return node; }},
  createDocumentFragment() {{
    const segment = new Element('', '#FRAGMENT');
    const append = segment.append.bind(segment);
    segment.append = (...items) => append(...items.map(item => typeof item === 'string' ? this.createTextNode(item) : item));
    return segment;
  }},
  createTreeWalker(root, _what, filter) {{
    const texts = [];
    function visit(element) {{
      if (element.ownText) {{
        const node = {{
          data: element.ownText,
          parentElement: element,
          replaceWith(fragment) {{
            element.ownText = '';
            const first = element.firstChild;
            for (const child of [...fragment.children]) element.insertBefore(child, first);
          }},
        }};
        if (filter.acceptNode(node) === NodeFilter.FILTER_ACCEPT) texts.push(node);
      }}
      element.children.forEach(visit);
    }}
    visit(root);
    let index = -1;
    return {{ get currentNode() {{ return texts[index]; }}, nextNode() {{ return texts[++index] ?? null; }} }};
  }},
  querySelector(selector) {{
    if (selector.startsWith('#screen-')) {{
      const [id, descendant] = selector.split(' ');
      return elements[id.slice(1)]?.querySelector(descendant) ?? null;
    }}
    return this.body.querySelector(selector);
  }},
  querySelectorAll(selector) {{
    if (selector === 'dialog' || selector === 'dialog[open]') return this.body.querySelectorAll(selector);
    if (selector !== '.entry-select') return [];
    return elements['entry-list'].querySelectorAll(selector);
  }}
}};
document.body.dataset.screen = 'wi';
elements['serve-bootstrap'] = new Element('serve-bootstrap', 'SCRIPT');
elements['serve-bootstrap'].textContent = JSON.stringify({{
  base_path: '/atk', stall_ms: 45000, host_name: 'node-test', wi_root: '/notes'
}});
globalThis.window = globalThis;
globalThis.matchMedia = () => ({{ matches: false, addEventListener() {{}} }});
globalThis.MutationObserver = class {{ observe() {{}} }};
globalThis.confirm = () => true;
const nativeTimeout = globalThis.setTimeout;
const nativeClearTimeout = globalThis.clearTimeout;
const scenarioDeadline = nativeTimeout(() => {{
  process.stderr.write('Nodeの画面試験が完了しませんでした');
  process.exitCode = 1;
}}, 5000);
const clearScenarioDeadline = () => nativeClearTimeout(scenarioDeadline);
globalThis.setTimeout = (callback, delay, ...args) =>
  nativeTimeout(callback, delay < 45000 ? Math.min(5, delay) : delay, ...args).unref();
globalThis.clearTimeout = nativeClearTimeout;
globalThis.setInterval = () => 1;
globalThis.clearInterval = () => undefined;
// 実サーバーは購読を登録した直後に`subscribed`を送る。画面の初期取得はこの合図を待つため、同じ順序で送る。
globalThis.EventSource = class {{
  constructor(url) {{
    this.url = url;
    this.listeners = {{}};
    Promise.resolve().then(() => this.listeners.subscribed?.({{data: '{{}}'}}));
  }}
  addEventListener(name, handler) {{ this.listeners[name] = handler; }}
}};
const fetchCalls = [];
let fetchHandler = async () => ({{ok: true, status: 200, statusText: 'OK', json: async () => ({{entries: [], warnings: []}})}});
globalThis.fetch = async (url, options = {{}}) => {{
  fetchCalls.push({{url, options}});
  const response = await fetchHandler(url, options);
  response.text ??= async () => '';
  response.headers ??= new Headers();
  response.clone ??= () => ({{...response}});
  return response;
}};
eval({json.dumps(executable)});
"""
    completed = subprocess.run(
        ["node", "--input-type=commonjs"],
        input=script,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
        env=isolation.build_host_environ() if environment is None else environment,
    )
    assert completed.returncode == 0, completed.stderr
    return typing.cast(dict[str, typing.Any], json.loads(completed.stdout))


def serving(app: quart.Quart) -> contextlib.AbstractAsyncContextManager[quart.testing.app.TestApp]:
    """Quartの`before_serving`と`after_serving`を実行する試験用のアプリを返す。  pyfltr: allow-comment

    `app.test_app()`は起動と終了の待ちの上限が6秒で、負荷下ではファイル監視などの起動がこれを超える。
    起動と終了の完了は同じくイベントで待ち、止まった時はpytest-timeoutの試験の上限で検出する。
    """
    served = quart.testing.app.TestApp(app, startup_timeout=_SERVING_TIMEOUT, shutdown_timeout=_SERVING_TIMEOUT)
    return typing.cast(contextlib.AbstractAsyncContextManager[quart.testing.app.TestApp], served)


_SERVING_TIMEOUT = 3600


class _FakeTimer(threading.Timer):
    def __init__(self, interval: float, function: typing.Callable[..., None], args: tuple[typing.Any, ...] = ()) -> None:
        super().__init__(interval, function, args)
        self.cancelled = False

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        self.cancelled = True


_STALE_SEARCH_SCRIPT = """
@DECLARATION@
let searchStarted;
const searchReady = new Promise(resolve => { searchStarted = resolve; });
setDisplayMode('search');
elements['search-input'].value = 'old';
fetchHandler = async url => {
  if (url.includes('q=old')) {
    searchStarted();
    return @PENDING@;
  }
  if (url.includes('q=new')) {
    return {ok: true, status: 200, statusText: 'OK', json: async () => ({
      entries: [{kind: 'awi', state: 'inbox', filename: 'new.md', summary: 'new'}], warnings: []
    })};
  }
  throw new Error('想定外のURL: ' + url);
};
const oldRequest = loadEntries({announce: true});
await searchReady;
elements['search-input'].value = 'new';
const newRequest = loadEntries({announce: true});
await newRequest;
"""


def stale_search_script(declaration: str, pending_promise: str) -> str:
    return _STALE_SEARCH_SCRIPT.replace("@DECLARATION@", declaration).replace("@PENDING@", pending_promise)


UNANSWERED_UWI_TEXT = (
    "---\nstate: inbox\ntype: uwi\ntarget_repo: example/repo\n---\n\n## 質問\n\n質問？\n\n## 回答\n\n"
    "<!-- ユーザーはこの行以降に回答を追記する -->\n"
)
"""回答欄が空のUWIの本文。"""

AWI_TEXT = "---\nstate: inbox\ntype: awi\ntarget_repo: example/repo\n---\n\n本文\n"
"""最小のAWIの本文。"""


def make_inbox_and_processing(private_notes: pathlib.Path, *, legacy_layout: bool = False) -> tuple[pathlib.Path, pathlib.Path]:
    inbox = wi_entry_files.entry_path(private_notes, "entry.md", legacy_layout=legacy_layout).parent
    processing = wi_entry_files.entry_path(private_notes, "entry.md", state="processing", legacy_layout=legacy_layout).parent
    return inbox, processing


def _three_screen_app(tmp_path: pathlib.Path) -> typing.Any:
    return serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
        plans_context=serve_plans.create_context(root=tmp_path / "plans", hostname="local-host"),
        sessions_context=serve_sessions.create_context(
            hostname="local-host",
            claude_home=tmp_path / "claude",
            codex_home=tmp_path / "codex",
        ),
    )


class _BlockingSync:
    """同期処理の代替。呼び出し回数を数え、テストが解放するまで完了しない。"""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def __call__(self, *_args: object, **_kwargs: object) -> bool:
        self.calls += 1
        self.started.set()
        self.release.wait()
        return True


def _sync_app(tmp_path: pathlib.Path, operations: wi_operations.Operations) -> typing.Any:
    """同期APIの検証用に、指定した操作を使うアプリを生成する。"""
    return serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
        operations=operations,
    )


def _write_detail_entry(tmp_path: pathlib.Path, text: str, *, legacy_layout: bool = False) -> None:
    path = wi_entry_files.entry_path(tmp_path, "entry.md", legacy_layout=legacy_layout)
    path.write_text(text, encoding="utf-8")


def _stub_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    stopped: list[str],
) -> None:
    current = state.ServeState(tmp_path)
    monkeypatch.setattr(current, "start", lambda loop: None)
    monkeypatch.setattr(current, "stop", lambda: stopped.append("stop"))
    monkeypatch.setattr(serve, "_atk_serve_state", types.SimpleNamespace(ServeState=lambda root: current))


def _write_repo_entry(
    root: pathlib.Path, state_name: str, filename: str, target_repo: str, *, legacy_layout: bool = False
) -> None:
    path = wi_entry_files.entry_path(root, filename, state=state_name, legacy_layout=legacy_layout)
    state_line = "" if legacy_layout else f"state: {state_name}\n"
    path.write_text(
        f"---\n{state_line}target_repo: {target_repo}\ntype: awi\n---\n\n本文\n",
        encoding="utf-8",
    )


_BATCH_TEXT = (
    "# awi\n## target_repo: github.com/example/foo\n"
    "### keep.md [inbox]\n---\nstate: inbox\ntarget_repo: github.com/example/foo\ntype: awi\n---\n\n取り込む本文\n\n"
)


def _patch_batch_repo_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    """一括取り込みで使うロック・remote同期・commitを無効化する。"""

    @contextlib.contextmanager
    def lock(_path: pathlib.Path, **_kwargs: object) -> typing.Generator[None]:
        yield

    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)


def _session_review_awi(
    body: str,
    *,
    entry_type: str = "awi",
    source: str | None = "session-review",
) -> str:
    source_line = f"source: {source}\n" if source is not None else ""
    return f"---\nstate: inbox\ntype: {entry_type}\ntarget_repo: example/repo\n{source_line}---\n\n{body}"


def _patch_comment_edit_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    """ユーザーコメントAPIテストでGit同期だけを無効化する。"""

    @contextlib.contextmanager
    def lock(_path: pathlib.Path, **_kwargs: object) -> typing.Generator[None]:
        yield

    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_wi_sync, "push_pending_commits", lambda _path: None)


def _disable_wi_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """WI画面の操作がprivate-notesで行うロック・pull・commit・pushを、何もしない処理へ差し替える。"""

    @contextlib.contextmanager
    def lock(_path: pathlib.Path, **_kwargs: object) -> typing.Generator[None]:
        yield

    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_wi_sync, "push_pending_commits", lambda _path: None)
