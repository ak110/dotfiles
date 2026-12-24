"""この会話が投入したUWIへの回答を検出し、通知本文を組み立てる。  pyfltr: allow-comment

PostToolUseフックから毎回呼ばれる。確かめる対象は、`atk wi add`が投入時にセッション状態へ記録したUWI
（`_common/uwi_watch.py`）だけであり、記録が空の会話はprivate-notesを読まない。
回答が付いたUWIは通知し、通知を出力した後に届けた回答の鍵を残す（`finish_notice`）。
採用・不採用で終了したUWIは通知せずに記録から外す。

投入元の会話は`atk wi add`が解決する。委譲先が投入したUWIは委譲の最上位の会話へ記録される。
投入元を解決できずに投入されたUWIは、どの会話へも通知しない。

`git pull`は実行しない。同一ホストのWeb UIおよびCLIからの回答はローカルファイルを
直接更新するため、pullなしで観測できる。他端末からの回答は、このホストで次にpullが
実行されるまで観測できない。
"""

from typing import NamedTuple
lazy import json
lazy import time

lazy from agent_toolkit._atk.wi import uwi_answers as _uwi_answers
lazy from agent_toolkit._atk.wi import uwi_scan as _uwi_scan
lazy from agent_toolkit._common import uwi_watch as _uwi_watch
lazy from agent_toolkit._common.session_state import read_state, update_state
lazy from agent_toolkit._hooks import notice_render
lazy from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID

_SCAN_ANSWERED_KEYS = ("uwi_answered_by_repo", "tbd_answered_by_repo")
"""全WIを走査して回答を検出していた実装が残した、通知済みの基準値の状態キー。後ろは改名前のキー。  pyfltr: allow-comment

値は`{エージェント識別子: {対象リポジトリID: 回答済みのファイル名一覧}}`の2段辞書である。
配布をまたいで稼働し続ける会話は、投入時の記録を持たずにこのキーだけを持つ。
その会話が投入済みのUWIも通知の対象に保つため、`_adopt_scan_state`が1回だけ走査して記録へ引き継ぐ。
状態ファイルの回収期限（`session_state.STALE_STATE_MAX_AGE_SECONDS`）を過ぎた後のバージョン更新以降に、引き継ぎごと撤去できる。
"""

_SCAN_FINGERPRINT_KEYS = ("uwi_fingerprint_by_repo", "tbd_fingerprint_by_repo")
"""同じ実装が残した、変化検出用の指紋の状態キー。引き継ぎの時に基準値と併せて消す。"""

_ADOPT_RETRY_KEY = "uwi_adopt_retry_at"
"""引き継ぎをやり直してよい時刻（エポック秒）の状態キー。

引き継ぎを終えられなかった会話が、ツール実行のたびに全WIを走査し直さないために持つ。
引き継ぎの完了時に基準値と併せて消す。
"""

_ADOPT_RETRY_SECONDS = 60.0
"""引き継ぎを終えられなかった後、次に走査するまで空ける秒数。"""


def _baseline(state: dict) -> dict | None:
    for key in _SCAN_ANSWERED_KEYS:
        by_agent = state.get(key)
        by_repo = by_agent.get(MAIN_AGENT_ID) if isinstance(by_agent, dict) else None
        if isinstance(by_repo, dict):
            return by_repo
    return None


def _adopt_scan_state(session_id: str, state: dict) -> list[str]:
    """走査方式の基準値を持つ会話が投入した未通知のUWIを、1回だけ走査して記録へ引き継ぐ。

    基準値を記録済みの対象リポジトリごとに、未回答のUWIと、回答済みで基準値にないUWIを引き継ぐ。
    保存先を解決できない場合と走査が不完全な場合は、基準値を保って投入時の記録だけを返し、
    `_ADOPT_RETRY_SECONDS`秒が過ぎた後の呼び出しでやり直す。
    読めた分だけで引き継ぎを終えると、読めなかったUWIの回答を通知する機会を失うためである。
    状態を書けなかった場合は空の一覧を返し、次の呼び出しでやり直す。
    """
    recorded = _uwi_watch.awaiting(state)
    now = time.time()
    retry_at = state.get(_ADOPT_RETRY_KEY)
    if isinstance(retry_at, (int, float)) and not isinstance(retry_at, bool) and now < retry_at:
        return recorded
    baseline = _baseline(state) or {}
    own: set[str] = set()
    root = _uwi_scan.private_notes_root()
    complete = root is not None
    if root is not None:
        for target_repo, notified in baseline.items():
            if isinstance(target_repo, str) and isinstance(notified, list):
                scan = _uwi_scan.scan_active_uwis(root, target_repo)
                complete = complete and scan.complete
                own.update(
                    entry.filename
                    for entry in scan.entries
                    if entry.submitter_session == session_id and not (entry.answered and entry.filename in notified)
                )
    if not complete:
        update_state(session_id, lambda current: {**current, _ADOPT_RETRY_KEY: now + _ADOPT_RETRY_SECONDS})
        return recorded
    adopted: list[str] = []

    def _adopt(current: dict) -> dict:
        nonlocal adopted
        for key in (*_SCAN_ANSWERED_KEYS, *_SCAN_FINGERPRINT_KEYS, _ADOPT_RETRY_KEY):
            current.pop(key, None)
        current[_uwi_watch.STATE_KEY] = sorted(own.union(_uwi_watch.awaiting(current)))
        adopted = _uwi_watch.awaiting(current)
        return current

    return adopted if update_state(session_id, _adopt) else []


_CLAIMS_KEY = "uwi_answer_claims"
"""通知を組み立てたが、出力の完了を記録していない回答の鍵と、組み立てた時刻（エポック秒）の状態キー。  pyfltr: allow-comment"""

_CLAIM_SECONDS = 120.0
"""出力の完了を待つ秒数。過ぎても記録がなければ、hookが止まったとみなして通知し直す。  pyfltr: allow-comment"""


class AnswerNotice(NamedTuple):
    text: str
    receipt: str


def _discard(session_id: str, finished: list[str], answered: dict[str, list[str]], keys: list[str]) -> bool:
    def _update(current: dict) -> dict:
        _uwi_answers.record_settled(current, finished, answered, keys)
        _store_claims(current, {key: at for key, at in _claims(current).items() if key not in keys})
        baseline = _baseline(current)
        if baseline is not None:
            for target_repo, filenames in answered.items():
                notified = baseline.get(target_repo)
                if isinstance(notified, list):
                    baseline[target_repo] = sorted({*notified, *filenames})
        return current

    return update_state(session_id, _update)


def _claims(state: dict) -> dict[str, float]:
    claims = state.get(_CLAIMS_KEY)
    return {key: at for key, at in claims.items() if isinstance(at, (int, float))} if isinstance(claims, dict) else {}


def _store_claims(state: dict, claims: dict[str, float]) -> None:
    if claims:
        state[_CLAIMS_KEY] = claims
    else:
        state.pop(_CLAIMS_KEY, None)


def _claim(session_id: str, keys: list[str]) -> bool:
    """並行して動くhookが同じ回答を重ねて通知しないよう、出力の前に回答を押さえる。  pyfltr: allow-comment

    別のhookが押さえているか、届け終えた回答を含むときは押さえずに偽を返し、次の呼び出しで判定し直す。
    """
    now = time.time()
    claimed = False

    def _update(current: dict) -> dict | None:
        nonlocal claimed
        live = {key: at for key, at in _claims(current).items() if at <= now < at + _CLAIM_SECONDS}
        awaiting = _uwi_watch.awaiting(current)
        for key in keys:
            filename, separator, _post = key.partition("#")
            if key in live or filename not in awaiting or (separator and _uwi_answers.delivered(current, key)):
                return None
        _store_claims(current, live | dict.fromkeys(keys, now))
        claimed = True
        return current

    return update_state(session_id, _update) and claimed


def build_notice(session_id: str) -> AnswerNotice | None:
    state = read_state(session_id)
    if any(key in state for key in _SCAN_ANSWERED_KEYS):
        awaiting = _adopt_scan_state(session_id, state)
    else:
        awaiting = _uwi_watch.awaiting(state)
    if not awaiting:
        return None
    root = _uwi_scan.private_notes_root()
    if root is None:
        return None

    finished, answered, keys = _uwi_answers.find_settled(root, awaiting, state)
    if not answered:
        if finished:
            _discard(session_id, finished, answered, keys)
        return None
    if not _claim(session_id, keys):
        return None
    receipt = json.dumps({"finished": finished, "answered": answered, "keys": keys}, ensure_ascii=False)
    return AnswerNotice(notice_render.uwi_answered(answered=answered), receipt)


def finish_notice(session_id: str, receipt: str) -> None:
    delivered = json.loads(receipt)
    if not _discard(session_id, delivered["finished"], delivered["answered"], delivered["keys"]):
        raise OSError("UWIへの回答の送達を記録できない")
