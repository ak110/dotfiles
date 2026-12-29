import {BASE_PATH, hostCheck, recoverRead} from "./common.js";
import {keepResponse} from "./kept_reads.js";

export const keptLoading = label => () => [document.querySelector(".process-loop-status-tools"), label];
export const SCREEN = "process-loop";
export const PAGE_SIZE = 200;
export const REFRESH_SIZE = 50;
export const BACKGROUND_REFRESH_MS = 30_000;
export const UNKNOWN = "未確認";
export const READING = "取得中…";

export const view = {
  wanted: null,
  selected: null,
  switching: null,
  guessed: false,
  names: new Map(),
};
// 控えた状況の場所は、最新の応答と違うことがある。発話の応答は、最新の状況が届くまで場所を限らない。
// pyfltr: allow-comment(判断の理由)
export const decidedHost = () => view.guessed ? null : view.wanted;
export const tabTops = {overview: 0, repositories: 0, directives: 0, log: 0, intervene: 0};

export const kept = new Map();
export const KEPT_KINDS = ["status", "reports", "directives", "repositories", "transcript"];
export const keptFor = (kind, host) => kept.get(`${kind} ${host}`);

export function placeFailure(response, host, message) {
  // 別の場所の失敗は手元の`atk serve`がJSONで返す。JSONでない応答は、手前のプロキシが`atk serve`へ届かない時に返る。
  // pyfltr: allow-comment(判断の理由)
  const answered = response.headers.get("Content-Type")?.includes("json");
  return Object.assign(new Error(message), host && answered ? {check: hostCheck(view.names.get(host) ?? host)} : {});
}

// 選んでいない場所の先読みは、隠れた画面と同じ順番で送り、押した操作と表示中の場所を待たせない。 pyfltr: allow-comment(判断の理由)
const OTHER_PLACES = `${SCREEN}-other`;

export async function readPlace(kind, host, {screen = SCREEN, ...options} = {}) {
  const response = await recoverRead(screen, placeUrl(kind, host), options);
  const data = await response.json();
  const ready = {
    reports: () => isReading(data) || Array.isArray(data.reports),
    directives: () => isReading(data) || data.state === "ok" && Array.isArray(data.policies),
    repositories: () => isReading(data) || (data.state === "ok" && Array.isArray(data.repositories)),
  }[kind] ?? (() => true);
  if (!response.ok || (data.host ?? "") !== host || !ready()) throw new Error(`${kind}を取得できません（HTTP ${response.status}）。`);
  if (isReading(data) && options.kept) throw new Error(`${kind}の控えはまだ読み終えていません。`);
  if (!isReading(data) && !options.kept) kept.set(`${kind} ${host}`, data);
  return data;
}

export const isReading = page => page.state === "reading";

export function keepTranscript(host, page) {
  const last = keptFor("transcript", host);
  if (page.joined && !last) return;
  if (!last && !page.events.length) return;
  const events = last && page.joined ? [...last.events, ...page.events] : page.events;
  if (events.length > 2 * PAGE_SIZE) kept.delete(`transcript ${host}`);
  else kept.set(`transcript ${host}`, {host, events, stale: page.stale, before: last && page.joined ? last.before : page.before});
}

// 開いた時の最初の読み取りは、場所を選んだ時だけURLに場所が入る。 pyfltr: allow-comment(判断の理由)
export function keepOpeningTranscript(host) {
  const page = keptFor("transcript", host);
  if (page && !view.switching && host === view.wanted) keepResponse(transcriptUrl({place: view.selected}), Response.json(page));
}

export async function prepare(kind, host, options) {
  try {
    if (kind !== "transcript") {
      await readPlace(kind, host, {...options, screen: OTHER_PLACES});
      return;
    }
    const newest = keptFor(kind, host)?.events.at(-1)?.position;
    const page = await fetchPage(null, {limit: newest ? REFRESH_SIZE : PAGE_SIZE, after: newest, place: host, screen: OTHER_PLACES});
    if (!isReading(page) && (page.host ?? "") === host && host !== view.wanted) keepTranscript(host, page);
  } catch {}
}

let transcriptsPreparedAt = 0;
export function prepareOtherPlaces() {
  const due = Date.now() - transcriptsPreparedAt >= BACKGROUND_REFRESH_MS;
  if (due) transcriptsPreparedAt = Date.now();
  for (const host of view.names.keys()) {
    if (host === view.wanted) continue;
    for (const kind of KEPT_KINDS) if ((kind === "transcript" && due) || !keptFor(kind, host)) void prepare(kind, host);
  }
}

export function placeUrl(path, host) {
  return `${BASE_PATH}/api/process-loop/${path}${host === null ? "" : `?${new URLSearchParams({place: host})}`}`;
}

function transcriptUrl({cursor, limit = PAGE_SIZE, after, host, place}) {
  const query = new URLSearchParams({limit: String(limit)});
  if (cursor) query.set("before", cursor);
  if (cursor) query.set("host", host);
  if (after) query.set("after", after.join(":"));
  if (place !== null) query.set("place", place);
  return `${BASE_PATH}/api/process-loop/transcript?${query}`;
}

export async function fetchPage(cursor, {limit, after, host = "", place = decidedHost() ?? view.selected, screen = SCREEN, ...options} = {}) {
  const response = await recoverRead(screen, transcriptUrl({cursor, limit, after, host, place}), options);
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw placeFailure(response, cursor ? host : place, body?.error ?? `オーケストレーターの発話を取得できません（HTTP ${response.status}）。`);
  }
  return response.json();
}
