// WI画面の状態・状態集合と要素の識別。
// エラー表示は既存のError契約に合わせ、error.messageを直接参照する。
export const KIND_LABELS = {awi: 'awi', uwi: 'uwi', unknown: 'unknown'};
// 確認状態の値ごとの表示名。キーを持たない項目は表示しない。
export const STATE_LABELS = {
  inbox: 'inbox', processing: 'processing', hold: 'hold', adopted: 'adopted', rejected: 'rejected',
  cooldown: 'cooldown', answered: 'answered', unknown: 'unknown',
  active: 'active', processable: 'processable', all: 'all'
};
export const PROCESSABLE_STATES = new Set(['inbox', 'processing']);
export const MUTABLE_STATES = new Set(['inbox', 'processing', 'hold']);
export const EDITABLE_STATES = new Set(['inbox', 'processing', 'hold', 'adopted', 'rejected']);
export const TERMINAL_STATES = new Set(['adopted', 'rejected']);
export const DELETABLE_STATES = new Set(['inbox', 'processing', 'hold', 'adopted', 'rejected']);
export const ENTRY_PAGE_SIZE = 100;
// processingの項目の所有者の判定。時刻では戻さないため、判定と経過から続けるか戻すかをユーザーが決める。 pyfltr: allow-comment
const OWNER_KIND_LABELS = {
  conversation: '会話', delegate: '委譲先', lane: 'レーン', process_loop: '巡回', user: 'ユーザー', legacy: '旧版の着手'
};
const OWNER_STATUS_LABELS = {
  alive: '稼働中', other_host: '所有者のホストが判定', unknown: '判定できない', ended: '終了（次の照会で戻る）'
};
// 一覧のチップは列幅を抑えるため短い表記にし、完全な表記はtitleと詳細に出す。 pyfltr: allow-comment
const OWNER_STATUS_SHORT_LABELS = {alive: '稼働中', other_host: '他ホストが判定', unknown: '判定できない', ended: '終了・次で戻る'};
// 一覧のチップと詳細・読み上げで同じ値を使えるよう、所有者・判定・経過を分けて返す。 pyfltr: allow-comment
export function ownerParts(owner) {
  const hours = Math.floor(owner.elapsed_seconds / 3600);
  const elapsed = hours >= 24 ? `${Math.floor(hours / 24)}日${hours % 24}時間` : hours ? `${hours}時間` : `${Math.floor(owner.elapsed_seconds / 60)}分`;
  return {
    who: `${OWNER_KIND_LABELS[owner.kind] || owner.kind}@${owner.host}`,
    status: OWNER_STATUS_LABELS[owner.status] || owner.status,
    shortStatus: OWNER_STATUS_SHORT_LABELS[owner.status] || owner.status,
    elapsed,
    warning: owner.status === 'unknown' || owner.status === 'ended'
  };
}
export function ownerText(owner) {
  if (!owner) return '';
  const parts = ownerParts(owner);
  return `${parts.who}・${parts.status}・着手から${parts.elapsed}`;
}
// owner・旧形式のleaseは判定と経過を添えた要約を別に表示するため、生の値を重ねない。 pyfltr: allow-comment
export const FRONTMATTER_EXCLUDED_KEYS = new Set(['type', 'origin_session', 'origin_locator', 'owner', 'lease']);

export const wiState = {
  entries: [],
  currentEntry: null,
  detailOrigin: null,
  detailOriginKey: '',
  detailRequestGeneration: 0,
  detailSessionGeneration: 0,
  listRequestGeneration: 0,
  targetRepoRequestGeneration: 0,
  // 系統を登録したrepositoryの識別子から`{branches, default_branch}`への対応。系統を登録しなければ空。
  branchRegistry: {},
  repoCandidates: [],
  repoNames: null,
  knownEntryRequestGeneration: 0,
  listLoadingVisible: false,
  listRequestPending: false,
  detailRequestPending: false,
  userListOperationGeneration: 0,
  userListOperationPending: false,
  externalListReloadPending: false,
  pendingListAnnouncement: false,
  detailRefreshRequired: false,
  // 確認状態の同期が完了しなかった案内。失敗した操作自身のローカル書込みが外部変更として通知され、
  // 詳細の自動再取得が警告欄を消すため、同じ詳細を開いている間だけ再取得後に同じ案内を表示し直す。
  // 詳細を閉じるか別の項目を開くと`detailSessionGeneration`が変わり、案内は表示されなくなる。
  syncIncompleteNotice: null,
  unconfirmedDetailSave: null,
  // 詳細ダイアログから送信した変更操作の応答を待つ間か、その間に詳細の再読込を保留したか。
  detailMutationPending: false,
  detailReloadDeferred: false,
  deleteDialogEntrySnapshot: '',
  searchTimer: null,
  searchComposing: false,
  displayMode: 'normal',
  waitingAdvancePending: false,
  waitingSavedFilename: '',
  cooldownTimer: null,
  entryStateDisplays: new Map(),
  currentPage: 1,
  pagination: {page: 1, page_size: ENTRY_PAGE_SIZE, page_count: 1, total_count: 0},
  knownEntryBaselineReady: false,
  knownEntryFilenames: new Set(),
  pendingOperations: new Set(),
  dialogOrigins: new Map(),
  dialogStack: [],
  refreshFocusRequested: false,
  noticeTimer: null,
  noticeOrigin: null,
  lastFocusedElement: null
};

export const byId = id => document.getElementById(id);
export function repositoryName(value, original = value, names = wiState.repoNames) {
  if (typeof value !== "string" || !value) return "—";
  return (names && Object.hasOwn(names, value) && names[value]) ||
    original.split("/").at(-1) || "—";
}

export function repositoryCollisionNames() {
  const repos = new Set([...wiState.repoCandidates,
    ...Object.keys(wiState.repoNames ?? {}), ...wiState.entries.map(entry => entry.target_repo_id || entry.target_repo)]);
  const seen = new Set();
  const repeated = new Set();
  for (const repo of repos) {
    if (typeof repo !== "string" || !repo) continue;
    const name = repositoryName(repo);
    if (seen.has(name)) repeated.add(name);
    else seen.add(name);
  }
  return repeated;
}
export const entryKey = entry => entry ? entry.filename : '';
export const isPlainPrimaryClick = event =>
  event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
export const deleteEntrySnapshot = entry => entry ? JSON.stringify([
  entryKey(entry), entry.state, entry.content, entry.target_repo || '', entry.summary || ''
]) : '';
