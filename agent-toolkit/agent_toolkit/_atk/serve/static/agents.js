import {decorateWiReferences} from "./wi_reference.js";
import {formatDisplayTime, SERVE_HOST, contentShown, orderedHosts, BASE_PATH, loadingState, setBusy, hostCheck, placeNodes, recoverRead, retryDisplayedRead, retryReadsNow, stopDisplayedRetry} from "./common.js";
import {createCurrentRead} from "./current_read.js";
import {holdFocus, itemsWith} from "./focus_keeper.js";
import {registerScreen} from "./shell.js";
import {writeRequest} from "./write_request.js";

const hosts = document.getElementById("agents-hosts");
const rootStatuses = {"稼働中": "running", "終了": "terminated", "不明": "unknown"};
const waitingLabel = "利用上限の解除待ち";
const retryLabel = "API再試行";
const LIST_FAILURE = "エージェント一覧を取得できません。";

async function fetchJson(url, {signal, kept, preload = false, prompt = false}) {
  const response = await recoverRead("agents", BASE_PATH + url, {signal, kept, prompt, ...(preload ? {headers: {"X-Atk-Preload": "1"}} : {})});
  if (!response.ok) {
    const kind = response.headers.get("X-Atk-Read-Failure");
    const body = kind ? await response.json().catch(() => null) : null;
    throw Object.assign(new Error(body?.error ?? `HTTP ${response.status}`), {
      status: response.status, kind
    });
  }
  return response.json();
}

function agentText(className, value) {
  const span = document.createElement("span");
  span.className = className;
  span.textContent = value;
  return span;
}

function statusOf(agent) {
  return Object.hasOwn(rootStatuses, agent.status) ? rootStatuses[agent.status] : (agent.status ?? "");
}

function displayKind(agent, state) {
  if (state !== "running" || agent.retry_detail == null) return "normal";
  return agent.action?.startsWith(waitingLabel) ? "waiting" : "retry";
}

function attentionReasons(agent, state, kind = displayKind(agent, state)) {
  return [
    ...(!state ? ["unknown"] : []),
    ...(["interrupted", "expired"].includes(state) ? [state] : []),
    ...(kind === "waiting" ? [waitingLabel] : kind === "retry" ? [retryLabel] : []),
    ...(agent.record_error ? ["記録を開けない"] : []),
  ];
}

// 解除時刻が不明な時にサーバーが返す文言で、statuslineとの共有契約のため値そのものは変えない。
// pyfltr: allow-comment(判断の理由)
const UNKNOWN_RESET = "解除時刻確認中";

function elapsedLabel(kind) {
  return kind === "normal" ? "経過時間" : "待ち経過";
}

function fillMetric(cell, field, label, value, state) {
  cell.removeAttribute("title");
  cell.replaceChildren();
  if (!value) return;
  cell.title = value;
  const valueNode = agentText(field === "status" ? "agent-value status-chip" : "agent-value", value);
  if (field === "status") valueNode.dataset.state = state === "completed" ? "terminated" : state;
  cell.append(agentText("visually-hidden", `${label}: `), valueNode);
}

function agentMetrics(agent, state, kind) {
  const usage = ["usage", "コンテキスト使用量", agent.usage];
  const elapsed = ["elapsed", elapsedLabel(kind), agent.elapsed];
  let fields;
  if (kind === "waiting") {
    fields = [["reset", "解除予定", agent.retry_detail === UNKNOWN_RESET ? "" : agent.retry_detail], elapsed, usage];
  } else if (kind === "retry") {
    fields = [
      ["http", "HTTP状態", agent.retry_detail], elapsed,
      ["count", "再試行回数", agent.retry_count], usage,
    ];
  } else {
    fields = [elapsed, usage];
  }
  const metrics = document.createElement("div");
  metrics.className = "agent-metrics ui-cluster";
  for (const [field, label, value] of fields) {
    const cell = document.createElement("span");
    cell.className = `agent-${field}`;
    fillMetric(cell, field, label, value, state);
    metrics.append(cell);
  }
  return metrics;
}

function agentRow(agent) {
  const row = document.createElement("div");
  row.className = "agent-row ui-table-row ui-indent ui-cluster";
  row.dataset.density = "loose";
  const identity = document.createElement("div");
  identity.className = "agent-identity";
  const target = agent.record ? document.createElement("a") : document.createElement("span");
  if (agent.record) {
    target.href = BASE_PATH + "/sessions?" + new URLSearchParams(agent.record);
    target.dataset.screenLink = "";
  }
  target.className = "agent-name";
  const name = agent.name || agent.engine || "エージェント";
  const [, label, engine] = name.match(/^(.*\S) (\([^()]+\))$/) ?? [];
  if (engine) target.append(`${label} `, agentText("agent-engine identifier", engine));
  else target.textContent = name;
  const caption = document.createElement("div");
  caption.className = "agent-caption ui-cluster";
  caption.dataset.density = "compact";
  caption.append(target);
  if (agent.title) {
    const title = agentText("agent-title text-clip", agent.title);
    title.title = agent.title;
    caption.append(title);
  }
  const action = agent.action?.startsWith("commandExecution:")
    ? agent.action.match(/(?:^|\s)command=([\s\S]*)$/)?.[1] || "コマンドを実行中"
    : agent.action;
  const subline = [action, agent.record_error].filter(Boolean).join(" · ");
  identity.append(caption);
  if (subline) {
    const details = document.createElement("details");
    details.className = "agent-action-detail";
    const summary = document.createElement("summary");
    summary.dataset.marker = "end";
    summary.append(
      agentText("agent-action secondary-text text-clip", subline),
      agentText("agent-action-collapse secondary-text", "詳細を閉じる"),
    );
    const fullText = document.createElement("div");
    fullText.className = "ui-table-row";
    fullText.textContent = subline;
    decorateWiReferences(fullText);
    details.append(summary, fullText);
    identity.append(details);
  }
  const state = statusOf(agent);
  const kind = displayKind(agent, state);
  if (attentionReasons(agent, state, kind).length) row.dataset.attention = "";
  row.append(identity, agentMetrics(agent, state, kind));
  if (kind === "normal" && state && state !== "running") {
    const status = document.createElement("span");
    status.className = "agent-status";
    fillMetric(status, "status", "状態", state, state);
    row.append(status);
  }
  return row;
}

function agentList() {
  const list = document.createElement("ul");
  list.className = "agent-list ui-list";
  list.setAttribute("role", "list");
  return list;
}

function anonymous(root) {
  return !root.name && !root.engine && !root.title && statusOf(root) === "unknown";
}

function agentTree(roots) {
  const top = [];
  for (const root of roots) {
    const ancestors = [];
    const base = anonymous(root) ? 1 : 0;
    const place = (agent, depth) => {
      const node = {agent, children: []};
      (depth ? ancestors[depth - 1].children : top).push(node);
      ancestors.length = depth;
      ancestors.push(node);
    };
    if (!base) place(root, 0);
    for (const child of root.children) {
      const nested = Number.isInteger(child.depth) && child.depth > 0 ? child.depth : 1;
      place(child, Math.min(nested - base, ancestors.length));
    }
  }
  return top;
}

// 名前のリンクと詳細の本文は、選択中の文字とクリックを失わないよう、中身が変わった時だけ入れ替える。
// pyfltr: allow-comment(判断の理由)
function updateRow(row, fresh) {
  const identity = row.querySelector(":scope > .agent-identity");
  const shown = [...identity.children];
  const parts = [...fresh.querySelector(":scope > .agent-identity").children];
  placeNodes(identity, parts.map(part => shown.find(node => node.isEqualNode(part)) ?? part));
  placeNodes(row, [identity, ...[...fresh.children].slice(1)]);
  row.toggleAttribute("data-attention", fresh.hasAttribute("data-attention"));
}

const shownValues = new WeakMap();

function updateItem(item, agent, depth) {
  const values = JSON.stringify(agent, (key, value) => ["elapsed", "children", "depth"].includes(key) ? undefined : value);
  let row = item.querySelector(":scope > .agent-row");
  if (shownValues.get(item) === values) {
    updateElapsed(row, agent);
  } else {
    const fresh = agentRow(agent);
    const detail = fresh.querySelector(".agent-action-detail");
    if (detail) detail.open = Boolean(row?.querySelector(".agent-action-detail[open]"));
    if (row) {
      updateRow(row, fresh);
    } else {
      item.prepend(fresh);
      row = fresh;
    }
    shownValues.set(item, values);
  }
  row.dataset.depth = String(depth);
  item.classList.toggle("list-row", depth === 0);
}

function renderAgents(list, nodes, depth, existing) {
  const items = nodes.map(({agent}) => {
    let item = existing.get(agent.id);
    existing.delete(agent.id);
    if (!item) {
      item = document.createElement("li");
      item.dataset.agentId = agent.id;
    }
    updateItem(item, agent, depth);
    return item;
  });
  placeNodes(list, items);
  nodes.forEach(({children}, index) => {
    let nested = items[index].querySelector(":scope > ul");
    if (!children.length) {
      nested?.remove();
      return;
    }
    if (!nested) {
      nested = agentList();
      items[index].append(nested);
    }
    renderAgents(nested, children, depth + 1, existing);
  });
}

function holdSelection(content) {
  const selection = getSelection();
  const {anchorNode, anchorOffset, focusNode, focusOffset} = selection;
  if (selection.isCollapsed) return () => {};
  return () => {
    const moved = selection.anchorNode !== anchorNode || selection.focusNode !== focusNode;
    if (moved && content.contains(anchorNode) && content.contains(focusNode)) {
      selection.setBaseAndExtent(anchorNode, anchorOffset, focusNode, focusOffset);
    }
  };
}

function renderRoots(content, roots, heading) {
  const restoreFocus = holdFocus(content, {
    items: itemsWith("data-agent-id"),
    fallback: (item, near) => [item?.querySelector(":scope > .agent-row :is(.agent-name[href], summary)"), ...near(), heading],
  });
  const restoreSelection = holdSelection(content);
  const tree = agentTree(roots);
  if (tree.length) {
    const existing = new Map([...content.querySelectorAll("[data-agent-id]")].map(item => [item.dataset.agentId, item]));
    const list = content.querySelector(":scope > ul") ?? agentList();
    placeNodes(content, [list]);
    renderAgents(list, tree, 0, existing);
  } else if (!content.querySelector(":scope > .empty-state")) {
    content.replaceChildren(agentText("empty-state", "稼働中の会話・委譲先はありません。"));
  }
  restoreFocus();
  restoreSelection();
}

function updateElapsed(row, agent) {
  const cell = row.querySelector(".agent-elapsed");
  const value = agent.elapsed ?? "";
  if (!cell || cell.title === value) return;
  fillMetric(cell, "elapsed", elapsedLabel(displayKind(agent, statusOf(agent))), value);
}

function createHostFailure(content, heading) {
  const area = document.createElement("div");
  area.className = "agent-host-failure ui-notice";
  area.dataset.tone = "warning";
  area.hidden = true;
  const line = document.createElement("div");
  line.className = "ui-split";
  const message = agentText("agent-host-failure-text", "");
  message.setAttribute("role", "status");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "button-secondary";
  button.textContent = "再取得";
  line.append(message, button);
  area.append(line);
  content.before(area);
  return {
    button,
    show(text) {
      if (message.textContent !== text) message.textContent = text;
      area.hidden = false;
    },
    hide() {
      if (area.contains(document.activeElement)) heading.focus({preventScroll: true});
      area.hidden = true;
      message.textContent = "";
    },
  };
}

function watchHost(content, host, heading, signal) {
  const key = `host:${host}`;
  const issues = document.createElement("div");
  issues.className = "ui-notice";
  issues.setAttribute("role", "status");
  issues.dataset.tone = "warning";
  issues.hidden = true;
  content.before(issues);
  const failure = host === null ? null : createHostFailure(content, heading);
  let shown = false;
  let timer;
  const refresh = () => read.refresh();
  showLoading();
  function showLoading() {
    if (!shown && !content.hasChildNodes()) content.append(loadingState(`${heading.textContent}のエージェント一覧を取得中`));
  }
  function clearLoading() {
    if (!shown) content.replaceChildren();
  }
  // ほかのホストの表示は続くため、共通の帯ではなく、このホストの枠に理由を出す。 pyfltr: allow-comment(判断の理由)
  function showFailure(error, {failure: kind}) {
    const temporary = kind === "temporary";
    if (temporary) retryDisplayedRead("agents", key, refresh);
    else stopDisplayedRetry("agents", key);
    if (temporary && !error.kind) {
      failure.hide();
      showLoading();
      return false;
    }
    clearLoading();
    failure.show(`${shown ? "一覧を更新できません。" : "一覧を取得できません。"} ${error.message}` +
      (temporary ? ` ${hostCheck(host)}` : ""));
    return true;
  }
  const url = "/api/agents/list" + (host === null ? "" : "?" + new URLSearchParams({host}));
  const read = createCurrentRead({
    screen: "agents", target: host, kept: true, keptLoading: () => [heading, "エージェント一覧を取得中"],
    read: async (_target, {signal: reading, first, kept}) => {
      if (!kept) clearTimeout(timer);
      const payload = await fetchJson(url, {signal: reading, kept, preload: host === null && first, prompt: host !== null});
      if (payload.error) throw new Error(payload.error);
      if (!kept) {
        const foreground = document.body.dataset.screen === "agents" && !document.hidden;
        timer = setTimeout(refresh, foreground ? 2000 : 30_000);
      }
      return payload;
    },
    notYetRead: payload => payload.pending,
    show: (payload, {kept}) => {
      if (!kept) {
        stopDisplayedRetry("agents", key);
        failure?.hide();
      }
      if (host === null) contentShown("agents", {kept});
      const messages = (payload.allocation_issues ?? []).map(([at, message]) =>
        at == null ? message : formatDisplayTime(at * 1000) + "　" + message);
      if (issues.textContent !== messages.join("")) {
        issues.hidden = !messages.length;
        issues.replaceChildren(...messages.map(message => {
          const item = document.createElement("div");
          item.className = "ui-notice-text";
          item.textContent = message;
          return item;
        }));
      }
      renderRoots(content, payload.roots, heading);
      shown = true;
    },
    ...(host === null ? {key: "list", message: LIST_FAILURE, beforeNotice: clearLoading} : {refuse: showFailure}),
  });
  function showLatest() {
    retryReadsNow("agents");
    void refresh();
  }
  if (failure) {
    const {button} = failure;
    button.addEventListener("click", async () => {
      if (button.getAttribute("aria-busy")) return;
      setBusy(button, true);
      try {
        await writeRequest(`${BASE_PATH}/api/agents/refresh?${new URLSearchParams({host})}`, {method: "POST"});
      } catch {
        // 届かない時は、続く読み直しが理由を示す。 pyfltr: allow-comment(判断の理由)
      } finally {
        setBusy(button, false);
        if (!signal.aborted) showLatest();
      }
    });
    document.addEventListener("atk-observation", ({detail}) => {
      if (detail.kind === "resync" || (detail.kind === "agents-list" && detail.host === host)) showLatest();
    }, {signal});
  }
  document.addEventListener("atk-screen-change", ({detail}) => {
    if (detail === "agents") void refresh();
  }, {signal});
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && document.body.dataset.screen === "agents") void refresh();
  }, {signal});
  signal.addEventListener("abort", () => {
    clearTimeout(timer);
    stopDisplayedRetry("agents", key);
    read.leave();
  });
  void refresh();
}

const remoteHosts = data => orderedHosts(data.remote, null).filter(hostname => hostname !== null);

function addHost(hostname, listeningSignal) {
  const removal = new AbortController();
  const signal = AbortSignal.any([listeningSignal, removal.signal]);
  const section = document.createElement("section");
  section.className = "agents-host ui-panel ui-stack";
  section.dataset.plain = "";
  section.dataset.density = "tight";
  const heading = document.createElement("h4");
  heading.className = "agent-host-heading section-heading";
  heading.textContent = hostname ?? SERVE_HOST;
  heading.tabIndex = -1;
  const content = document.createElement("div");
  section.append(heading, content);
  hosts.append(section);
  watchHost(content, hostname, heading, signal);
  return () => {
    removal.abort();
    section.remove();
  };
}

let listening = null;
document.addEventListener("atk-observation", ({detail}) => {
  if (detail.kind !== "hosts" || !listening) return;
  listening.abort();
  const restoreFocus = holdFocus(hosts, {fallback: () => hosts.querySelector(".agent-host-heading")});
  hosts.replaceChildren();
  init();
  restoreFocus();
});

function watchHosts(signal) {
  const removers = new Map();
  const loading = loadingState("ホスト一覧を取得中");
  hosts.append(loading);
  const read = createCurrentRead({
    screen: "agents", key: "hosts", message: LIST_FAILURE, target: null, kept: true,
    read: (_target, {signal: reading, kept}) => fetchJson("/api/agents/hosts", {signal: reading, kept}),
    show: (data, {kept}) => {
      const names = remoteHosts(data);
      // 控えたホストごとに印が出る。 pyfltr: allow-comment(判断の理由)
      if (!kept || names.length) loading.remove();
      for (const [hostname, remove] of removers) {
        if (names.includes(hostname)) continue;
        remove();
        removers.delete(hostname);
      }
      for (const hostname of names) if (!removers.has(hostname)) removers.set(hostname, addHost(hostname, signal));
    },
    beforeNotice: () => loading.remove(),
  });
  signal.addEventListener("abort", read.leave);
  void read.refresh();
}

function init() {
  listening = new AbortController();
  addHost(null, listening.signal);
  watchHosts(listening.signal);
}

registerScreen("agents", {init});
