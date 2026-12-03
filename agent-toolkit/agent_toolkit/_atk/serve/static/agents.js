import {decorateWiReferences} from "./wi_reference.js";
import {recordUpdateSuccess, setDisplayedReadError, BASE_PATH, recoverRead} from "./common.js";
import {registerScreen} from "./shell.js";

const hosts = document.getElementById("agents-hosts");
const overview = document.getElementById("agents-overview");
const attention = document.getElementById("agents-attention");
const hostStates = [];
const rootStatuses = {"稼働中": "running", "終了": "terminated", "不明": "unknown"};
const waitingLabel = "利用上限の解除待ち";
const retryLabel = "API再試行";

async function fetchJson(url) {
  const response = await recoverRead("agents", BASE_PATH + url);
  if (!response.ok) throw new Error(`一覧の取得に失敗しました（HTTP ${response.status}）。`);
  return response.json();
}

function agentText(className, value) {
  const span = document.createElement("span");
  span.className = className;
  span.textContent = value;
  return span;
}

function agentProgress(label) {
  const progress = document.createElement("progress");
  progress.className = "monitor-progress";
  progress.setAttribute("aria-label", label);
  return progress;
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
    ...(!state || state === "unknown" ? ["unknown"] : []),
    ...(["failed", "interrupted", "expired"].includes(state) ? [state] : []),
    ...(kind === "waiting" ? [waitingLabel] : kind === "retry" ? [retryLabel] : []),
    ...(agent.record_error && !agent.record_unsupported ? ["記録を開けない"] : []),
  ];
}

function agentMetrics(agent, state, kind) {
  const usage = ["usage", "コンテキスト使用量", agent.usage];
  const elapsed = ["elapsed", kind === "normal" ? "経過時間" : "待ち経過", kind === "normal" ? agent.elapsed : (agent.elapsed || "?")];
  let fields;
  if (kind === "waiting") {
    fields = [["reset", "解除予定", agent.retry_detail || "解除時刻確認中"], elapsed, usage];
  } else if (kind === "retry") {
    fields = [
      ["http", "HTTP状態", agent.retry_detail || "HTTP ?"], elapsed,
      ["count", "再試行回数", agent.retry_count], usage,
    ];
  } else {
    fields = [elapsed, usage, ["status", "状態", state]];
  }
  const metrics = document.createElement("div");
  metrics.className = "agent-metrics";
  for (const [field, label, value] of fields) {
    const cell = document.createElement("span");
    cell.className = `agent-${field}`;
    if (value) {
      cell.title = value;
      const valueNode = agentText(field === "status" ? "agent-value status-chip" : "agent-value", value);
      if (field === "status") valueNode.dataset.state = state === "completed" ? "terminated" : state;
      cell.append(agentText("visually-hidden", `${label}: `), valueNode);
    }
    metrics.append(cell);
  }
  return metrics;
}

function issueCounts(roots) {
  const counts = new Map();
  for (const root of roots) {
    for (const agent of [root, ...root.children]) {
      for (const reason of attentionReasons(agent, statusOf(agent))) counts.set(reason, (counts.get(reason) ?? 0) + 1);
    }
  }
  return [...counts].map(([reason, count]) => `${reason} ${count}件`);
}

function renderOverview() {
  if (!overview || !attention) return;
  const issues = hostStates.filter(host => host.failed || host.issues?.length);
  const message = issues.length ? `${issues.length}件` : "";
  overview.closest("section").hidden = !message;
  if (overview.textContent !== message) overview.textContent = message;
  for (const host of hostStates) {
    const description = [host.failed ? "一覧を取得できません" : "", ...(host.issues ?? [])].filter(Boolean).join(" · ");
    if (!description && host.notice.contains(document.activeElement)) host.heading.focus({preventScroll: true});
    host.notice.hidden = !description;
    if (host.noticeText.textContent !== description) host.noticeText.textContent = description;
  }
  attention.hidden = issues.length === 0;
}

function agentRow(agent, depth) {
  const item = document.createElement("li");
  item.dataset.agentId = agent.id;
  const row = document.createElement("div");
  row.className = "agent-row list-row";
  row.style.setProperty("--agent-depth", depth);
  const identity = document.createElement("div");
  identity.className = "agent-identity";
  const target = agent.record ? document.createElement("a") : document.createElement("span");
  if (agent.record) target.href = BASE_PATH + "/sessions?" + new URLSearchParams(agent.record);
  target.className = "agent-name";
  target.textContent = agent.name || agent.engine || "エージェント";
  const caption = document.createElement("div");
  caption.className = "agent-caption";
  caption.append(target);
  const action = agent.action?.startsWith("commandExecution:")
    ? agent.action.match(/(?:^|\s)command=([\s\S]*)$/)?.[1] || "コマンドを実行中"
    : agent.action;
  const subline = [action, agent.record_error].filter(Boolean).join(" · ");
  identity.append(caption);
  if (subline) {
    const details = document.createElement("details");
    details.className = "agent-action-detail";
    const summary = document.createElement("summary");
    summary.append(
      agentText("agent-action secondary-text text-clip", subline),
      agentText("agent-action-collapse secondary-text", "詳細を閉じる"),
    );
    const fullText = document.createElement("p");
    fullText.textContent = subline;
    decorateWiReferences(fullText);
    details.append(summary, fullText);
    identity.append(details);
  }
  const state = statusOf(agent);
  const kind = displayKind(agent, state);
  if (attentionReasons(agent, state, kind).length) row.dataset.attention = "";
  row.append(identity, agentMetrics(agent, state, kind));
  item.append(row);
  return item;
}

function agentList() {
  const list = document.createElement("ul");
  list.className = "agent-list";
  list.setAttribute("role", "list");
  return list;
}

function appendRoot(list, root) {
  const item = agentRow(root, 0);
  list.append(item);
  const ancestors = [item];
  for (const child of root.children) {
    const depth = Number.isInteger(child.depth) && child.depth > 0 ? Math.min(child.depth, ancestors.length) : 1;
    const parent = ancestors[depth - 1];
    let children = parent.querySelector(":scope > ul");
    if (!children) {
      children = agentList();
      parent.append(children);
    }
    const childItem = agentRow(child, depth);
    children.append(childItem);
    ancestors.length = depth;
    ancestors.push(childItem);
  }
}

function renderRoots(content, roots, heading) {
  const activeElement = document.activeElement;
  const focused = content.contains(activeElement) ? activeElement.closest("[data-agent-id]") : null;
  const opened = new Set([...content.querySelectorAll(".agent-action-detail[open]")].map(
    detail => detail.closest("[data-agent-id]").dataset.agentId,
  ));
  if (!roots.length) {
    content.replaceChildren(agentText("empty-state", "稼働中の会話・委譲先はありません。"));
    if (focused) heading.focus({preventScroll: true});
    return;
  }
  const list = agentList();
  for (const root of roots) appendRoot(list, root);
  let sameTarget;
  for (const item of list.querySelectorAll("[data-agent-id]")) {
    if (opened.has(item.dataset.agentId)) {
      const detail = item.querySelector(":scope > .agent-row .agent-action-detail");
      if (detail) detail.open = true;
    }
    if (item.dataset.agentId === focused?.dataset.agentId) sameTarget = item.querySelector(":scope > .agent-row");
  }
  content.replaceChildren(list);
  if (focused) {
    const target = activeElement.tagName === "SUMMARY" ? sameTarget?.querySelector("summary") :
      [...(sameTarget?.querySelectorAll("a") ?? [])].find(link => link.href === activeElement.href);
    (target ?? sameTarget?.querySelector(".agent-name[href], summary") ?? heading).focus({preventScroll: true});
  }
}

function watchHost(content, host, hostState) {
  let pending = false;
  let timer;
  let failed = false;
  let hasSnapshot = false;
  let snapshot;
  async function refresh() {
    clearTimeout(timer);
    if (pending) return;
    pending = true;
    const params = new URLSearchParams({terminated: "0"});
    if (host !== null) params.set("host", host);
    try {
      const payload = await fetchJson("/api/agents/list?" + params);
      if (payload.error) throw new Error(payload.error);
      hasSnapshot = true;
      const next = JSON.stringify(payload.roots);
      if (snapshot !== next) {
        renderRoots(content, payload.roots, hostState.heading);
        snapshot = next;
      }
      failed = false;
      hostState.loading = false;
      hostState.failed = false;
      hostState.issues = issueCounts(payload.roots);
      renderOverview();
      recordUpdateSuccess("agents", host);
    } catch {
      failed = true;
      if (!hasSnapshot) content.replaceChildren(agentText("secondary-text", "一覧は未取得です。"));
      hostState.loading = false;
      hostState.failed = true;
      renderOverview();
      setDisplayedReadError("agents", host, `${host ?? "ローカル"}のエージェント一覧を取得できません。`, refresh);
    } finally {
      pending = false;
      if (!failed) {
        const foreground = document.body.dataset.screen === "agents" && !document.hidden;
        timer = setTimeout(refresh, foreground ? 2000 : 30_000);
      }
    }
  }
  void refresh();
}

async function init() {
  if (hosts.dataset.initialized) return;
  hosts.dataset.initialized = "true";
  if (overview) overview.textContent = "";
  const hostProgress = agentProgress("ホスト一覧を取得中");
  hosts.append(hostProgress);
  try {
    const data = await fetchJson("/api/agents/hosts");
    recordUpdateSuccess("agents", "hosts");
    for (const hostname of [null, ...data.remote]) {
      const section = document.createElement("section");
      const heading = document.createElement("h4");
      heading.className = "agent-host-heading section-heading";
      heading.textContent = hostname ?? `${data.local}（ローカル）`;
      heading.tabIndex = -1;
      const content = document.createElement("div");
      content.append(agentProgress(`${heading.textContent}のエージェント一覧を取得中`));
      section.append(heading, content);
      hosts.append(section);
      const notice = document.createElement("li");
      notice.hidden = true;
      const jump = document.createElement("button");
      jump.className = "button-text";
      jump.type = "button";
      jump.textContent = heading.textContent;
      jump.addEventListener("click", () => heading.focus());
      const noticeText = agentText("", "");
      notice.append(jump, noticeText);
      attention?.append(notice);
      const hostState = {heading, notice, noticeText, loading: true};
      hostStates.push(hostState);
      watchHost(content, hostname, hostState);
    }
  } catch (cause) {
    if (overview) overview.textContent = "ホスト一覧は未取得です。";
    setDisplayedReadError("agents", "hosts", cause.message, init);
    delete hosts.dataset.initialized;
  } finally {
    hostProgress.remove();
  }
}
registerScreen("agents", {init});
