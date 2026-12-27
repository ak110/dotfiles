import {identifierElement, keepEqualNodes, orderedRepositories, repositoryShortName, loadingState} from "./common.js";
import {createCurrentRead} from "./current_read.js";
import {UNKNOWN, keptFor, keptLoading, readPlace, tabTops} from "./process_loop_places.js";

// ワークアイテム画面の一覧の上にある件数（`wi_list.js`）と同じ名前・順・数え方にする。
// 並びは`index.html`の表の列と合わせる。 pyfltr: allow-comment(連動先)
const REPOSITORY_COUNTS = ["unstarted", "waiting", "processing"];
const LANE_STATE_LABELS = {"担当が動作中": "動作中"};
const repositoriesState = document.getElementById("process-loop-repositories-state");
const repositoryTable = document.getElementById("process-loop-repositories");
const repositoryRows = document.getElementById("process-loop-repositories-body");
let repositoriesKey = null;
let repositoriesCurrent = false;

function tableCell(tag, role, ...children) {
  const cell = document.createElement(tag);
  cell.setAttribute("role", role);
  cell.append(...children);
  return cell;
}

function countCell(count) {
  if (count !== 0) return tableCell("td", "cell", String(count));
  const zero = document.createElement("span");
  zero.className = "visually-hidden";
  zero.textContent = "0";
  return tableCell("td", "cell", zero);
}

function laneUsage(lanes) {
  const usage = document.createElement("span");
  usage.className = "process-loop-lane-usage";
  usage.textContent = lanes ? `${lanes.used} / ${lanes.limit}` : UNKNOWN;
  if (!lanes?.used) usage.dataset.idle = "";
  return usage;
}

function laneStates(lanes, ...before) {
  const states = document.createElement("span");
  states.className = "process-loop-lane-states ui-cluster";
  states.dataset.density = "loose";
  states.append(...before, ...Object.entries(lanes?.states ?? {}).filter(([, count]) => count).map(([name, count]) => {
    const state = document.createElement("span");
    if (name === "担当停止") state.dataset.state = "stopped";
    state.textContent = `${LANE_STATE_LABELS[name] ?? name} ${count}`;
    return state;
  }));
  return states;
}

function surplusLanes(lanes) {
  const usage = document.createElement("span");
  usage.append("余り枠 ", laneUsage(lanes));
  const line = laneStates(lanes, usage);
  line.dataset.surplus = "";
  return line;
}

function repositoryLanes(lanes) {
  const cell = tableCell("td", "cell", laneUsage(lanes), laneStates(lanes));
  if (lanes?.surplus) cell.append(surplusLanes(lanes.surplus));
  cell.className = "process-loop-repository-lanes";
  cell.dataset.group = "";
  return cell;
}

function renderRepositories(rows) {
  const listed = orderedRepositories(rows, row => row.repo);
  const shortName = row => repositoryShortName(row.repo, row.short_name);
  keepEqualNodes(repositoryRows, listed.map(row => {
    const line = document.createElement("tr");
    line.className = "ui-table-row";
    line.setAttribute("role", "row");
    const shared = listed.some(other => other.repo !== row.repo && shortName(other) === shortName(row));
    const name = shared ? row.repo : shortName(row);
    const heading = tableCell("th", "rowheader", identifierElement(row.branch === null ? name : `${name}（${row.branch}）`));
    heading.scope = "row";
    heading.title = row.name;
    if (heading.textContent.length > 9) heading.dataset.long = "";
    line.append(heading, ...REPOSITORY_COUNTS.map(key => countCell(row.counts[key])), repositoryLanes(row.lanes));
    return line;
  }));
  repositoryTable.hidden = !listed.length;
}

export function repositoriesUnavailable(host) {
  repositoriesCurrent = false;
  repositoriesState.hidden = false;
  repositoriesState.textContent = repositoriesKey
    ? "最新の件数を取得できません。前回取得した内容です。"
    : `件数を取得できません。${host ? "" : "失敗が続く場合は、手動起動なら端末の標準エラー、サービス起動なら atk serve logs で原因を確認してください。"}`;
}

function applyRepositories(data) {
  repositoriesState.hidden = data.repositories.length > 0;
  repositoriesState.textContent = data.repositories.length ? "" : "process-loopの対象のリポジトリはありません。";
  const key = JSON.stringify(data.repositories);
  if (key === repositoriesKey) return;
  repositoriesKey = key;
  renderRepositories(data.repositories);
}

const repositoriesRead = createCurrentRead({
  kept: true, keptLoading: keptLoading("リポジトリごとの件数を取得中"),
  read: (host, {signal, kept}) => readPlace("repositories", host, {signal, fresh: true, kept}),
  show: (data, {kept}) => {
    if (data.state === "reading") return;
    repositoriesCurrent = !kept;
    applyRepositories(data);
  },
  refuse: () => repositoriesUnavailable(repositoriesRead.target),
});

export function refreshRepositories(host, changed = false) {
  if (repositoriesRead.target === host) {
    if (changed || !(repositoriesCurrent || repositoriesRead.reading)) void repositoriesRead.refresh();
    return;
  }
  repositoriesKey = null;
  repositoriesCurrent = false;
  tabTops.repositories = 0;
  const data = keptFor("repositories", host);
  if (data) applyRepositories(data);
  else {
    repositoryTable.hidden = true;
    repositoriesState.hidden = false;
    repositoriesState.replaceChildren(loadingState("リポジトリごとの件数を取得中"));
  }
  void repositoriesRead.open(host);
}
