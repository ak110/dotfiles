// WI画面の状態・状態集合と要素の識別。
// エラー表示は既存のError契約に合わせ、error.messageを直接参照する。
import {repositoryShortName} from "./common.js";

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
// pyfltr: allow-comment processingの項目の所有者の判定。時刻では戻さないため、判定と経過から続けるか戻すかをユーザーが決める。
export function ownerText(owner) {
  if (!owner) return '';
  const hours = Math.floor(owner.elapsed_seconds / 3600);
  const elapsed = hours >= 24 ? `${Math.floor(hours / 24)}d${hours % 24}h` : hours ? `${hours}h` : `${Math.floor(owner.elapsed_seconds / 60)}m`;
  return `${owner.kind}@${owner.place} owner_status=${owner.status} elapsed=${elapsed}`;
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
  // 通常表示と判断待ちの1ページ目の直前の応答。クエリ文字列で引き、切り替えた瞬間に表示する。 pyfltr: allow-comment
  keptLists: new Map(),
  listLoadingVisible: false,
  listRequestPending: false,
  detailRequestPending: false,
  // 詳細を取得中の行の項目ごとの件数。取得中に一覧を描き直しても、新しい行へ取得中の表示を引き継ぐ。 pyfltr: allow-comment
  detailPendingKeys: new Map(),
  userListOperationGeneration: 0,
  userListOperationPending: false,
  externalListReloadPending: false,
  pendingListAnnouncement: false,
  detailRefreshRequired: false,
  unconfirmedDetailSave: null,
  // 詳細から送信し、応答を待っている変更操作。項目のファイル名から、押したボタンと操作の名前への対応。 pyfltr: allow-comment
  detailMutations: new Map(),
  // 開いている詳細の再読込を、操作の応答か詳細の取得を待つ間、保留したか。 pyfltr: allow-comment
  detailReloadDeferred: false,
  deleteDialogEntrySnapshot: '',
  searchTimer: null,
  searchComposing: false,
  displayMode: 'normal',
  waitingMovePending: false,
  // 書き換え中の自分の投稿のID。新しい投稿を書いている間は空。 pyfltr: allow-comment
  editingPostId: '',
  cooldownTimer: null,
  entryStateDisplays: new Map(),
  currentPage: 1,
  pagination: {page: 1, page_size: ENTRY_PAGE_SIZE, page_count: 1, total_count: 0},
  knownEntryBaselineReady: false,
  unknownBaselineFilenames: new Set(),
  unknownBaselineDirectories: new Set(),
  knownEntryFilenames: new Set(),
  pendingOperations: new Set(),
  dialogOrigins: new Map(),
  dialogStack: [],
  refreshFocusRequested: false,
  // まだ閉じていない失敗。新しい順に持ち、扱いは`wi_feedback.js`の`reportFailure`が決める。 pyfltr: allow-comment
  operationFailures: [],
  // 操作通知に出している、失敗ではない結果。 pyfltr: allow-comment
  operationResult: null,
  // ダイアログの結果表示の領域に出している、失敗ではない文。領域のIDから文への対応。 pyfltr: allow-comment
  dialogMessages: new Map(),
  noticeTimer: null,
  noticeOrigin: null,
  lastFocusedElement: null
};

export const byId = id => document.getElementById(id);
export function repositoryName(value, original = value, names = wiState.repoNames) {
  if (typeof value !== "string" || !value) return "—";
  return repositoryShortName(original, names && Object.hasOwn(names, value) ? names[value] : "") || "—";
}

export const entryKey = entry => entry ? entry.filename : '';
// 開いている項目へ送信中の操作のボタン。なければ`undefined`。 pyfltr: allow-comment
export const pendingDetailButton = () => wiState.detailMutations.get(entryKey(wiState.currentEntry))?.button;
export const isPlainPrimaryClick = event =>
  event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
export const deleteEntrySnapshot = entry => entry ? JSON.stringify([
  entryKey(entry), entry.state, entry.content, entry.target_repo || '', entry.summary || ''
]) : '';
