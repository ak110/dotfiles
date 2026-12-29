import {repositoryShortName} from "./common.js";

export const KIND_LABELS = {awi: 'awi', uwi: 'uwi', unknown: 'unknown'};
export const STATE_LABELS = {
  inbox: 'inbox', processing: 'processing', hold: 'hold', adopted: 'adopted', rejected: 'rejected',
  cooldown: 'cooldown', answered: 'answered', unknown: 'unknown',
  active: 'active', processable: 'processable', all: 'all'
};
export const PROCESSABLE_STATES = new Set(['inbox', 'processing']);
export const MUTABLE_STATES = new Set(['inbox', 'processing', 'hold']);
export const SETTABLE_STATES = new Set(['inbox', 'hold']);
export const EDITABLE_STATES = new Set(['inbox', 'processing', 'hold', 'adopted', 'rejected']);
export const TERMINAL_STATES = new Set(['adopted', 'rejected']);
export const DELETABLE_STATES = new Set(['inbox', 'processing', 'hold', 'adopted', 'rejected']);
export const ENTRY_PAGE_SIZE = 100;
export function ownerText(owner) {
  if (!owner) return '';
  const hours = Math.floor(owner.elapsed_seconds / 3600);
  const elapsed = hours >= 24 ? `${Math.floor(hours / 24)}d${hours % 24}h` : hours ? `${hours}h` : `${Math.floor(owner.elapsed_seconds / 60)}m`;
  return `${owner.kind}@${owner.place} owner_status=${owner.status} elapsed=${elapsed}`;
}
export const FRONTMATTER_EXCLUDED_KEYS = new Set(['type', 'origin_session', 'origin_locator', 'owner', 'lease']);

export const wiState = {
  entries: [],
  currentEntry: null,
  detailOriginKey: '',
  branchRegistry: {},
  repoCandidates: [],
  repoNames: null,
  registeredRepos: {values: [], names: {}},
  keptLists: new Map(),
  subscribed: Promise.resolve(),
  listLoadingVisible: false,
  listRequestPending: false,
  listMovePending: false,
  detailRequestPending: false,
  detailPendingKeys: new Map(),
  userListOperation: null,
  externalListReloadPending: false,
  pendingListAnnouncement: false,
  detailRefreshRequired: false,
  // 最後に届いた内容の`latest`と、その後に読めなかったか（`unread`）、削除されたか（`missing`）。 pyfltr: allow-comment(判断の理由)
  detailLatest: {},
  // ユーザーが選び、まだ反映していない設定と、それを送って結果が分からないままか。 pyfltr: allow-comment(判断の理由)
  detailChosen: {},
  detailChosenSent: false,
  // 届いた更新のうち、最後に読んだ内容だけからは分からないこと（`wi_detail_standing.js`が読む）。 pyfltr: allow-comment(連動先)
  detailNews: {},
  // ×で閉じた案内（`decideDetail`の`told`）。 pyfltr: allow-comment(連動先)
  detailDismissed: '',
  detailMutations: new Map(),
  unansweredMutation: null,
  deleteDialogEntrySnapshot: '',
  searchTimer: null,
  searchComposing: false,
  displayMode: 'normal',
  waitingMovePending: false,
  editingPostId: '',
  editingEntry: null,
  cooldownTimer: null,
  entryStateDisplays: new Map(),
  currentPage: 1,
  pagination: {page: 1, page_size: ENTRY_PAGE_SIZE, page_count: 1, total_count: null},
  knownEntryBaselineReady: false,
  unknownBaselineFilenames: new Set(),
  unknownBaselineDirectories: new Set(),
  knownEntryFilenames: new Set(),
  pendingOperations: new Set(),
  dialogOrigins: new Map(),
  dialogStack: [],
  operationFailures: [],
  dialogMessages: new Map()
};

export const byId = id => document.getElementById(id);
export const UNDECIDED_REPO = "undecided.invalid/atk/undecided";

export function repositoryName(value, original = value, names = wiState.repoNames) {
  if (value === UNDECIDED_REPO) return "対象は未定";
  if (typeof value !== "string" || !value) return "—";
  return repositoryShortName(original, names && Object.hasOwn(names, value) ? names[value] : "") || "—";
}

export const entryKey = entry => entry ? entry.filename : '';
const pendingDetailMutation = () => wiState.detailMutations.get(entryKey(wiState.currentEntry));
export const pendingDetailButton = () => pendingDetailMutation()?.button;
export const preparingDetailMutation = () => pendingDetailMutation()?.preparing === true;
export const leaveDetailMutation = () => pendingDetailMutation()?.leave?.();
export const isPlainPrimaryClick = event =>
  event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
export const deleteEntrySnapshot = entry => entry ? JSON.stringify([
  entryKey(entry), entry.state, entry.content, entry.target_repo || '', entry.summary || ''
]) : '';
