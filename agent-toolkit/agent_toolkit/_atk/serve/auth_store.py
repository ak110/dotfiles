"""`atk serve`のログインに使うパスキーとログインの記録を、このホストの状態の保存先（`state_dir`）に持つ。  pyfltr: allow-comment

`atk config`が`serve_auth`を有効にする時にも読むため、Webサーバーの依存を読み込まない。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import pathlib
import secrets
import time
from collections.abc import Callable, Generator
from typing import Any, NotRequired, TypedDict

from agent_toolkit._atk import config_settings
from agent_toolkit._common import file_lock, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError

SETTING = "serve_auth"

SESSION_SECONDS = 30 * 24 * 60 * 60
"""最後に使ってからログインが切れるまでの時間。  pyfltr: allow-comment"""

_TOUCH_SECONDS = 60 * 60
"""最後に使った時刻を書き直す間隔。要求ごとの書き込みを避ける。  pyfltr: allow-comment"""


class Passkey(TypedDict):
    id: str
    credential: str
    rp_id: str
    name: str
    created_at: float
    last_used_at: float | None
    sign_count: int
    transports: list[str]


class PasskeyView(TypedDict):
    id: str
    name: str
    rp_id: str
    created_at: float
    last_used_at: float | None


class Session(TypedDict):
    # Web Pushの購読を結び付ける識別子。確認し直してCookieの値を替えても変えない。  pyfltr: allow-comment
    id: str
    digest: str
    passkey: str
    authenticated_at: float
    used_at: float


class Record(TypedDict):
    # Cookieはポートを区別しないため、同じlocalhostへ転送した別のホストと名前が重ならない識別子を持つ。  pyfltr: allow-comment
    id: str
    user: str
    passkeys: list[Passkey]
    sessions: list[Session]


class PasskeyList(TypedDict):
    items: list[PasskeyView]
    error: NotRequired[str]


def path() -> pathlib.Path:
    return state_paths.state_dir() / "serve" / "auth.json"


def _new_record() -> Record:
    return {"id": secrets.token_hex(8), "user": base64_text(secrets.token_bytes(32)), "passkeys": [], "sessions": []}


def base64_text(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def load() -> Record | None:
    """記録を返す。1度も登録していなければ`None`を返す。  pyfltr: allow-comment"""
    source = path()
    try:
        data: Any = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not Record.__required_keys__ <= data.keys():
            raise ValueError("必要な項目がない")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ActionableError(
            f"パスキーの記録{source}を読めない: {error}",
            next_action=f"`atk config set {SETTING} false`で認証を無効にし、{source}を消してから登録し直す",
        ) from error
    return Record(id=data["id"], user=data["user"], passkeys=data["passkeys"], sessions=data["sessions"])


@contextlib.contextmanager
def _locked() -> Generator[None]:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.with_suffix(".lock").open("a+b") as lock:
        file_lock.acquire_lock(lock)
        try:
            yield
        finally:
            file_lock.release_lock(lock)


@contextlib.contextmanager
def editing() -> Generator[Record]:
    """他のプロセスと排他して記録を読み、ブロックが例外なく終われば保存する。  pyfltr: allow-comment"""
    with _locked():
        record = load() or _new_record()
        yield record
        atomic_write(path(), json.dumps(record, ensure_ascii=False, indent=2) + "\n")


def enabled() -> bool:
    return config_settings.raw_mutable_setting(SETTING) == "true"


@contextlib.contextmanager
def enabling() -> Generator[None]:
    """有効にする保存を、登録したパスキーがある時だけ通す。保存まで、最後の1件の削除と排他する。  pyfltr: allow-comment"""
    with _locked():
        record = load()
        if record is None or not record["passkeys"]:
            raise ActionableError(
                f"パスキーが1つも登録されていないため、{SETTING}を有効にできない",
                next_action="このホストの`atk serve`の設定画面の「パスキー」で登録してから有効にする",
            )
        yield


def passkey_list() -> PasskeyList:
    """設定画面へ示す登録の一覧を返す。読めない時も設定の表示を止めず、理由を添える。  pyfltr: allow-comment"""
    try:
        record = load()
    except ActionableError as error:
        return {"items": [], "error": f"{error.reason} 次の操作: {error.next_action}"}
    return {
        "items": [
            {
                "id": item["id"],
                "name": item["name"],
                "rp_id": item["rp_id"],
                "created_at": item["created_at"],
                "last_used_at": item["last_used_at"],
            }
            for item in (record["passkeys"] if record else [])
        ]
    }


def delete_passkey(passkey: str, confirm: Callable[[Record], None]) -> None:
    """パスキーと、そのパスキーのログインを消す。有効な間は最後の1件を消させない。  pyfltr: allow-comment"""
    with editing() as record:
        confirm(record)
        remaining = [item for item in record["passkeys"] if item["id"] != passkey]
        if len(remaining) == len(record["passkeys"]):
            raise ActionableError("指定したパスキーは登録されていない", next_action="設定画面を読み直して一覧を確かめる")
        if not remaining and enabled():
            raise ActionableError(
                f"{SETTING}が有効な間は、最後のパスキーを削除できない",
                next_action=f"先に別のパスキーを登録するか、{SETTING}をfalseにする",
            )
        record["passkeys"] = remaining
        record["sessions"] = [item for item in record["sessions"] if item["passkey"] != passkey]


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def cookie_name(record: Record) -> str:
    return f"atk_serve_{record['id']}"


def start_session(record: Record, passkey: str, *, replaces: str | None = None) -> str:
    """ログインを記録し、Cookieへ入れる値を返す。記録には値のハッシュだけを残す。  pyfltr: allow-comment"""
    now = time.time()
    token = secrets.token_urlsafe(32)
    old = _digest(replaces) if replaces else None
    login = next((item["id"] for item in record["sessions"] if item["digest"] == old), None) or secrets.token_hex(8)
    record["sessions"] = [
        item for item in record["sessions"] if item["digest"] != old and now - item["used_at"] < SESSION_SECONDS
    ]
    record["sessions"].append(
        {"id": login, "digest": _digest(token), "passkey": passkey, "authenticated_at": now, "used_at": now}
    )
    return token


def find_session(record: Record, token: str) -> Session | None:
    digest = _digest(token)
    now = time.time()
    return next(
        (
            item
            for item in record["sessions"]
            if secrets.compare_digest(item["digest"], digest) and now - item["used_at"] < SESSION_SECONDS
        ),
        None,
    )


def active_logins() -> set[str] | None:
    """続いているログインの識別子を返す。認証が無効なら、誰も断らないことを示す`None`を返す。  pyfltr: allow-comment"""
    if not enabled():
        return None
    record = load()
    now = time.time()
    return {item["id"] for item in (record["sessions"] if record else []) if now - item["used_at"] < SESSION_SECONDS}


def needs_touch(session: Session) -> bool:
    return time.time() - session["used_at"] >= _TOUCH_SECONDS


def touch_session(token: str) -> None:
    with editing() as record:
        if (session := find_session(record, token)) is not None:
            session["used_at"] = time.time()


def end_session(token: str) -> None:
    with editing() as record:
        digest = _digest(token)
        record["sessions"] = [item for item in record["sessions"] if item["digest"] != digest]
