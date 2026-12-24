import {BASE_PATH, recoverRead} from "./common.js";

export const SCREEN = "process-loop";
export const PAGE_SIZE = 200;
export const REFRESH_SIZE = 50;
// pyfltr: allow-comment 別の画面を表示している間も読み足し、切り替えた時に読み込みを待たせない。
export const BACKGROUND_REFRESH_MS = 30_000;
export const UNKNOWN = "未確認";
export const READING = "取得中…";

export const view = {
  // pyfltr: allow-comment 状況欄が最後に示したホスト（未取得はnull）。発話はこのホストの応答だけを採り、読み直しの最中も更新する。
  wanted: null,
  // pyfltr: allow-comment ユーザーが選んだ場所（serveの動く場所は空文字列）。未選択のnullと、選んだ場所が止まった後は、サーバーが選ぶ場所を見せる。
  selected: null,
  // pyfltr: allow-comment 切り替えの応答を待つ間だけ、失敗した時に戻す選択（selectedの前の値）を持つ。
  switching: null,
  // pyfltr: allow-comment 一覧に出している場所の名前。一覧が無い時（2か所未満）は空で、文は一覧の無い時の呼び方のままにする。
  names: new Map(),
};
// pyfltr: allow-comment タブごとのスクロール位置。場所が替わったタブは先頭へ戻す。
export const tabTops = {overview: 0, repositories: 0, directives: 0, log: 0, intervene: 0};

// pyfltr: allow-comment 場所ごとの直前の応答。場所を選んだ瞬間に見せ、新しい内容は裏で受け取って差し替える。
export const kept = new Map();
export const KEPT_KINDS = ["status", "reports", "directives", "repositories", "transcript"];
export const keptFor = (kind, host) => kept.get(`${kind} ${host}`);

// pyfltr: allow-comment 場所を開く時は、裏で先に読んでいる応答（prepare）に相乗りして待ちを減らす。その間の変更は、読み直し（fresh）が受け取る。
export async function readPlace(kind, host, options = {}) {
  const response = await recoverRead(SCREEN, placeUrl(kind, host), options);
  const data = await response.json();
  const ready = {
    reports: () => Array.isArray(data.reports),
    directives: () => data.state === "ok" && Array.isArray(data.kept),
    repositories: () => data.state === "reading" || (data.state === "ok" && Array.isArray(data.repositories)),
  }[kind] ?? (() => true);
  if (!response.ok || (data.host ?? "") !== host || !ready()) throw new Error(`${kind}を取得できません（HTTP ${response.status}）。`);
  if (data.state !== "reading") kept.set(`${kind} ${host}`, data);
  return data;
}

export function keepTranscript(host, page) {
  const last = keptFor("transcript", host);
  // pyfltr: allow-comment 差分の応答だけを持つと、それより前の発話が抜けて見える。
  if (page.joined && !last) return;
  // pyfltr: allow-comment サーバーがまだ読めていない場所も空の応答を返す。発話が無いと示さないよう、空は持たない。
  if (!last && !page.events.length) return;
  const events = last && page.joined ? [...last.events, ...page.events] : page.events;
  // pyfltr: allow-comment 溜まりすぎたら捨て、次の更新で最新のページから取り直す。
  if (events.length > 2 * PAGE_SIZE) kept.delete(`transcript ${host}`);
  else kept.set(`transcript ${host}`, {host, events, before: last && page.joined ? last.before : page.before});
}

// pyfltr: allow-comment 表示していない場所の内容。失敗しても画面には出さず、次の更新で取り直す。
export async function prepare(kind, host, options) {
  try {
    if (kind !== "transcript") {
      await readPlace(kind, host, options);
      return;
    }
    const newest = keptFor(kind, host)?.events.at(-1)?.position;
    const page = await fetchPage(null, {limit: newest ? REFRESH_SIZE : PAGE_SIZE, after: newest, place: host});
    // pyfltr: allow-comment 応答を待つ間にこの場所が選ばれたら、続きは表示側が足す。
    if ((page.host ?? "") === host && host !== view.wanted) keepTranscript(host, page);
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

export async function fetchPage(cursor, {limit = PAGE_SIZE, after, host = "", place = view.wanted ?? view.selected, ...options} = {}) {
  const query = new URLSearchParams({limit: String(limit)});
  if (cursor) query.set("before", cursor);
  if (cursor) query.set("host", host);
  if (after) query.set("after", after.join(":"));
  if (place !== null) query.set("place", place);
  const response = await recoverRead(SCREEN, `${BASE_PATH}/api/process-loop/transcript?${query}`, options);
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.error ?? `オーケストレーターの発話を取得できません（HTTP ${response.status}）。`);
  }
  return response.json();
}
