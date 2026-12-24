import {identifierElement, orderedRepositories, repositoryShortName, loadingState} from "./common.js";
import {createCurrentRead} from "./current_read.js";
import {UNKNOWN, keptFor, readPlace, tabTops} from "./process_loop_places.js";

// pyfltr: allow-comment ワークアイテム画面の一覧の上にある件数（wi_list.js）と同じ名前・順・数え方にする。並びはindex.htmlの表の列と合わせる。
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

// pyfltr: allow-comment 0件は空欄に見せ、件数のある所が目立つようにする。
function countCell(count) {
  if (count !== 0) return tableCell("td", "cell", String(count));
  const zero = document.createElement("span");
  zero.className = "visually-hidden";
  zero.textContent = "0";
  return tableCell("td", "cell", zero);
}

function repositoryLanes(lanes) {
  const usage = document.createElement("span");
  usage.className = "process-loop-lane-usage";
  usage.textContent = lanes ? `${lanes.used} / ${lanes.limit}` : UNKNOWN;
  if (!lanes?.used) usage.dataset.idle = "";
  const states = document.createElement("span");
  states.className = "process-loop-lane-states ui-cluster";
  states.dataset.density = "loose";
  states.append(...Object.entries(lanes?.states ?? {}).filter(([, count]) => count).map(([name, count]) => {
    const state = document.createElement("span");
    if (name === "担当停止") state.dataset.state = "stopped";
    state.textContent = `${LANE_STATE_LABELS[name] ?? name} ${count}`;
    return state;
  }));
  const cell = tableCell("td", "cell", usage, states);
  cell.className = "process-loop-repository-lanes";
  cell.dataset.group = "";
  return cell;
}

function renderRepositories(rows) {
  const listed = orderedRepositories(rows, row => row.repo);
  const shortName = row => repositoryShortName(row.repo, row.short_name);
  repositoryRows.replaceChildren(...listed.map(row => {
    const line = document.createElement("tr");
    line.setAttribute("role", "row");
    // pyfltr: allow-comment 短い名前が重なる別のリポジトリは、見分けられるよう識別子で示す。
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
    : `件数を取得できません。${host ? "この場所のatkが古い場合は、更新すると表示されます。" : ""}`;
}

function applyRepositories(data) {
  // pyfltr: allow-comment 取得に失敗した後は、同じ内容が返っても失敗の文を消す。
  repositoriesState.hidden = data.repositories.length > 0;
  repositoriesState.textContent = data.repositories.length ? "" : "process-loopの対象のリポジトリはありません。";
  const key = JSON.stringify(data.repositories);
  if (key === repositoriesKey) return;
  repositoriesKey = key;
  renderRepositories(data.repositories);
}

const repositoriesRead = createCurrentRead({
  // pyfltr: allow-comment 知らせがなければ読み直さないため、裏で先に読んでいる応答に相乗りせず、最新を読む。
  read: (host, {signal}) => readPlace("repositories", host, {signal, fresh: true}),
  show: data => {
    if (data.state === "reading") return;
    repositoriesCurrent = true;
    applyRepositories(data);
  },
  refuse: () => repositoriesUnavailable(repositoriesRead.target),
});

// pyfltr: allow-comment 件数はserveが集計し、変わった時に知らせる（changed）。知らせのない更新では、読めていない時だけ読む。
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
