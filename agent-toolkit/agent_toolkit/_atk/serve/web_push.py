from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import io
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import pywebpush
import quart
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from agent_toolkit._atk import auth_store
from agent_toolkit._atk.serve import read_thread, wi_operations
from agent_toolkit._common import network_failures, network_retry, state_paths
from agent_toolkit._common.atomic_file import atomic_write

_LOGGER = logging.getLogger(__name__)
_FIXED_HOSTS = frozenset({"fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com"})
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:notify\.windows\.com|push\.apple\.com)")
_KEY = re.compile(r"[A-Za-z0-9_-]+")
_SEND_TIMEOUT = 5.0
_SCAN_INTERVAL_SECONDS = 5.0
# 406は、WNSが送信の頻度の超過を知らせる番号。 pyfltr: allow-comment
_RETRY_STATUSES = frozenset({*network_failures.TRANSIENT_HTTP_STATUS_CODES, 406})
WORKER_SCRIPT = Path(__file__).with_name("static") / "wi_push_worker.js"


def _endpoint(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"https://[a-z0-9.-]+/[!-~]{1,4096}", value):
        raise ValueError
    parts = urlsplit(value)
    if (
        (parts.netloc not in _FIXED_HOSTS and not _DOMAIN.fullmatch(parts.netloc))
        or parts.fragment
        or "#" in value
        or "\\" in value
    ):
        raise ValueError
    return value


def _decode_key(value: object, length: int) -> bytes:
    if not isinstance(value, str) or len(value) != (length * 8 + 5) // 6 or not _KEY.fullmatch(value):
        raise ValueError
    decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(decoded) != length:
        raise ValueError
    return decoded


def _subscription(data: dict) -> dict:
    endpoint = _endpoint(data.get("endpoint"))
    keys = data.get("keys")
    if not isinstance(keys, dict):
        raise ValueError
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _decode_key(keys.get("p256dh"), 65))
    _decode_key(keys.get("auth"), 16)
    return {"endpoint": endpoint, "keys": {key: keys[key] for key in ("p256dh", "auth")}}


def _send(subscription: dict, payload: str, key_path: Path, timeout: float = _SEND_TIMEOUT) -> int:
    endpoint = _endpoint(subscription["endpoint"])
    host = urlsplit(endpoint).netloc

    class NoRedirectSession(requests.Session):
        def send(self, request: requests.PreparedRequest, **kwargs) -> requests.Response:
            _endpoint(request.url)
            kwargs["allow_redirects"] = False
            return super().send(request, **kwargs)

    try:
        with NoRedirectSession() as session:
            session.trust_env = False
            response = pywebpush.webpush(
                subscription_info=subscription,
                data=payload,
                vapid_private_key=str(key_path),
                vapid_claims={"sub": "mailto:ak110@users.noreply.github.com"},
                requests_session=session,
                headers={"X-WNS-Type": "wns/raw"} if host.endswith(".notify.windows.com") else None,
                timeout=timeout,
                ttl=3600,
            )
            if isinstance(response, requests.Response):
                return response.status_code
            raise RuntimeError("Web PushサービスからHTTPの応答を取得できません")
    except pywebpush.WebPushException as error:
        if error.response is not None:
            return error.response.status_code
        raise


def _post_keys(entry: Mapping[str, Any], field: str) -> list[str]:
    posts = entry.get(field)
    return [f"{entry['filename']}#{post}" for post in posts if isinstance(post, str)] if isinstance(posts, list) else []


def _under(path: str, scope: str) -> bool:
    return scope == "." or path == scope or path.startswith(scope + "/")


def _remaining_scopes(previous: set[str], current: set[str]) -> set[str]:
    return {a for a in previous for b in current if _under(a, b)} | {b for b in current for a in previous if _under(b, a)}


def _targets(entry: Mapping[str, Any]) -> list[str]:
    """現在配信できる問いの鍵を返す。旧形式はファイル名を使う。  pyfltr: allow-comment"""
    if entry.get("kind") != "uwi" or entry.get("state") not in ("inbox", "processing") or entry.get("answered") is not False:
        return []
    return _post_keys(entry, "notify_posts") if isinstance(entry.get("notify_posts"), list) else [entry["filename"]]


def _payload(entry: Mapping[str, Any], key: str | None = None) -> str:
    # 通知はブラウザーの配信サービスを通りロック画面にも出るため、WIのタイトルと対象リポジトリを載せない。 pyfltr: allow-comment
    first = key is None or "#" not in key or key.partition("#")[2] == entry.get("first_post")
    return json.dumps(
        {
            "title": "新規未回答UWI" if first else "UWIに新しい投稿",
            "body": "",
            "url": "./?" + urlencode({"filename": entry["filename"]}),
        },
        ensure_ascii=False,
    )


class _DeliveryPending(Exception):
    pass


def _send_with_retry(subscription: dict, payload: str, key_path: Path) -> int:
    def attempt(remaining: float) -> int:
        try:
            status = _send(subscription, payload, key_path, remaining)
        except requests.exceptions.ConnectionError, requests.exceptions.Timeout:
            # 宛先の認証付きURLと応答本文を再試行のログに渡さない。 pyfltr: allow-comment
            raise _DeliveryPending("Web Pushの接続が切断されたか時間切れになった") from None
        if status in _RETRY_STATUSES:
            raise _DeliveryPending(f"Web Pushの一時失敗（HTTP {status}）")
        return status

    return network_retry.retry_call(
        attempt,
        deadline=time.monotonic() + _SEND_TIMEOUT,
        max_retries=2,
        retry_if=lambda error: isinstance(error, _DeliveryPending),
        logger=_LOGGER,
    )


class WebPush:
    def __init__(self, directory: Path) -> None:
        self.key_path = directory / "vapid.pem"
        self.known_path = directory / "known.json"
        self.subscriptions_path = directory / "subscriptions.json"
        self.lock = threading.Lock()
        self.scan_lock = threading.Lock()
        self.stopping = threading.Event()
        """走査は次の宛先へ送る前に見て、残りを未送信のまま保存して終える。  pyfltr: allow-comment"""

    def public_key(self) -> str:
        with self.lock:
            try:
                raw = self.key_path.read_bytes()
            except FileNotFoundError:
                key = ec.generate_private_key(ec.SECP256R1())
                raw = key.private_bytes(
                    serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
                )
                atomic_write(self.key_path, raw, fsync=True)
            loaded = serialization.load_pem_private_key(raw, password=None)
            if not isinstance(loaded, ec.EllipticCurvePrivateKey):
                raise ValueError
            data = loaded.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")

    def _subscriptions(self) -> dict:
        try:
            return json.loads(self.subscriptions_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def outcomes(self) -> dict[str, object]:
        """購読ごとの、最後の送信の結果を返す。断られていなければ番号の代わりに`"ok"`にする。  pyfltr: allow-comment"""
        with self.lock:
            return {endpoint: item.get("refused", "ok") for endpoint, item in self._subscriptions().items()}

    def _recipients(self) -> dict:
        """送ってよい購読を返す。`serve_auth`が有効な間は、続いているログインの購読だけにする。  pyfltr: allow-comment"""
        subscriptions = self._subscriptions()
        logins = auth_store.active_logins()
        if logins is None:
            return subscriptions
        return {endpoint: item for endpoint, item in subscriptions.items() if item.get("login") in logins}

    def update_subscription(
        self, endpoint: str, subscription: dict | None = None, *, remove: bool = False, login: str | None = None
    ) -> dict | None:
        """保存した購読を返す。購読が無ければ`None`を返す。  pyfltr: allow-comment"""
        with self.lock:
            subscriptions = self._subscriptions()
            if remove:
                subscriptions.pop(endpoint, None)
            else:
                # 購読したブラウザーがログインし直したら、画面の確認の時に今のログインへ結び付け直す。 pyfltr: allow-comment
                stored = subscriptions.get(endpoint)
                updated = subscription if subscription is not None else stored
                if updated is None:
                    return None
                if login is not None:
                    updated = {**updated, "login": login}
                if updated == stored:
                    return updated
                subscriptions[endpoint] = updated
            atomic_write(self.subscriptions_path, json.dumps(subscriptions))
            return subscriptions.get(endpoint)

    def _deliver(self, endpoint: str, payload: str) -> bool | None:
        """1つの宛先へ送り、届いたかを返す。宛先がもう無ければ`None`を返す。  pyfltr: allow-comment

        届かなかった理由は購読に`refused`として残し、その端末の画面が次の操作を示す。次に届いた時に消す。  pyfltr: allow-comment
        """
        with self.lock:
            subscription = self._recipients().get(endpoint)
        if subscription is None:
            return None
        try:
            status = _send_with_retry(subscription, payload, self.key_path)
        except _DeliveryPending:
            raise
        except Exception:  # noqa: BLE001  # 1宛先の失敗で他の送信を止めない。詳細は秘匿のため記録しない
            # ライブラリの例外文字列には宛先や応答本文が含まれ得る。 pyfltr: allow-comment
            _LOGGER.warning("Web Pushの送信に失敗しました")
            status = None
        delivered = status is not None and 200 <= status < 300
        if status in (404, 410):
            updated = None
        else:
            updated = {name: value for name, value in subscription.items() if name != "refused"}
            if not delivered:
                updated["refused"] = status
                if status is not None:
                    _LOGGER.warning("Web Pushの送信に失敗しました (HTTP %d)", status)
        if updated != subscription:
            with self.lock:
                latest = self._subscriptions()
                if latest.get(endpoint) == subscription:
                    if updated is None:
                        del latest[endpoint]
                    else:
                        latest[endpoint] = updated
                    atomic_write(self.subscriptions_path, json.dumps(latest))
        return delivered

    def notify(self, title: str, url: str) -> Delivery:
        # 題名はロック画面にも出るため、呼び出し元は報告の中身を入れない。 pyfltr: allow-comment
        payload = json.dumps({"title": title, "body": "", "url": url}, ensure_ascii=False)
        with self.lock:
            subscriptions = self._recipients()
        subscribed = delivered = 0
        for endpoint in subscriptions:
            try:
                outcome = self._deliver(endpoint, payload)
            except _DeliveryPending:
                _LOGGER.warning("Web Pushの送信に失敗しました")
                outcome = False
            subscribed += outcome is not None
            delivered += bool(outcome)
        return Delivery(subscribed, delivered)

    def scan(self, entries: Sequence[Mapping[str, Any]], warnings: list[dict[str, str]] | None = None) -> bool:
        """新しいUWIを送り、届いたか断られたかが決まった宛先があったかを返す。  pyfltr: allow-comment"""
        with self.scan_lock:
            return self._scan(entries, warnings or [])

    def _scan(self, entries: Sequence[Mapping[str, Any]], warnings: list[dict[str, str]]) -> bool:
        with self.lock:
            try:
                stored = json.loads(self.known_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                stored = None
            # 一覧の読取警告やスレッドの解析失敗では、配信済みの宛先を保って次の走査を待つ。 pyfltr: allow-comment
            directories = {w["unreadable_directory"] for w in warnings if "unreadable_directory" in w}
            unknown = {w["filename"] for w in warnings if "unreadable_directory" not in w}
            unknown.update(entry["filename"] for entry in entries if entry.get("notice_unreadable"))
            visible = [entry for entry in entries if entry["filename"] not in unknown]
            targets = {key: entry for entry in visible for key in _targets(entry)}
            observed = {entry["filename"] for entry in visible}
            observed.update(key for entry in visible for key in _post_keys(entry, "question_posts"))
            pending: dict[str, set[str]]
            baseline_unknown: set[str] = set()
            baseline_dirs: set[str] = set()
            pending_paths: dict[str, str] = {}
            if stored is None:
                known, pending = observed | targets.keys(), {}
                baseline_unknown = unknown
                baseline_dirs = directories
            elif isinstance(stored, list):
                known, pending = set(stored), {}
            else:
                known = set(stored["known"])
                pending = {name: set(sent) for name, sent in stored["pending"].items()}
                baseline_unknown.update(stored.get("baseline_unknown", ()))
                baseline_dirs.update(stored.get("baseline_dirs", ()))
                pending_paths.update(stored.get("pending_paths", {}))
            unknown_paths = {
                w["filename"]: w.get("notice_path", w["filename"]) for w in warnings if "unreadable_directory" not in w
            }
            unknown_paths.update(
                {e["filename"]: e.get("notice_path", e["filename"]) for e in entries if e.get("notice_unreadable")}
            )
            baseline_unknown.update(
                name for name, path in unknown_paths.items() if any(_under(path, scope) for scope in baseline_dirs)
            )
            known.update(
                key
                for key, entry in targets.items()
                if entry["filename"] in baseline_unknown
                or (
                    entry["filename"] not in known
                    and any(_under(entry.get("notice_path", entry["filename"]), scope) for scope in baseline_dirs)
                )
            )
            baseline_unknown &= unknown | (baseline_unknown - {e["filename"] for e in visible} if directories else set())
            baseline_dirs = _remaining_scopes(baseline_dirs, directories)
            settled = {
                name
                for name in pending
                if name.split("#", 1)[0] not in unknown
                and (
                    name.split("#", 1)[0] in observed
                    or not directories
                    or (name in pending_paths and not any(_under(pending_paths[name], scope) for scope in directories))
                )
            }
            known.update((observed | settled) - targets.keys())
            added = [(name, entry) for name, entry in targets.items() if name not in known]
            subscriptions = self._recipients() if added else {}
        decided = False
        for name, entry in added:
            payload = _payload(entry, name)
            sent = pending.get(name, set())
            remaining = False
            for endpoint in subscriptions:
                recipient = hashlib.sha256(endpoint.encode()).hexdigest()
                if recipient in sent:
                    continue
                if self.stopping.is_set():
                    remaining = True
                    break
                try:
                    # 断られた宛先には送り直さない。購読し直す画面の一覧に、未回答のUWIが出ている。 pyfltr: allow-comment
                    if self._deliver(endpoint, payload) is not None:
                        sent.add(recipient)
                        decided = True
                except _DeliveryPending:
                    remaining = True
            if remaining:
                pending[name] = sent
                if "notice_path" in entry:
                    pending_paths[name] = entry["notice_path"]
            else:
                known.add(name)
                pending.pop(name, None)
        for name in pending.keys() & known:
            del pending[name]
        state = {"known": sorted(known), "pending": {name: sorted(sent) for name, sent in pending.items()}}
        if pending_paths := {key: path for key, path in pending_paths.items() if key in pending}:
            state["pending_paths"] = pending_paths
        if baseline_dirs:
            state["baseline_dirs"] = sorted(baseline_dirs)
        if baseline_unknown:
            state["baseline_unknown"] = sorted(baseline_unknown)
        if state != stored:
            atomic_write(self.known_path, json.dumps(state), fsync=True)
        return decided


def default_directory() -> Path:
    return state_paths.state_dir() / "serve" / "web-push"


def screen_url(path: str) -> str:
    """`/process-loop`のような画面のパスを、購読の範囲（atk serveの公開パス）からの相対URLにする。  pyfltr: allow-comment"""
    if not path.startswith("/") or path.startswith("//") or "\\" in path or "#" in path:
        raise ValueError(f"画面のパスは/で始めてください: {path}")
    return "." + path


@dataclasses.dataclass(frozen=True)
class Delivery:
    subscribed: int
    """送信を試みた購読の数。0なら購読した端末が無い。  pyfltr: allow-comment"""
    delivered: int

    @property
    def failed(self) -> bool:
        """購読した端末があり、どれにも届かなかった。  pyfltr: allow-comment"""
        return self.subscribed > 0 and self.delivered == 0


def send(title: str, path: str) -> Delivery:
    """購読済みの全端末へ題名と画面のパスを送り、購読の数と届いた端末の数を返す。  pyfltr: allow-comment"""
    return WebPush(default_directory()).notify(title, screen_url(path))


def register(
    app: quart.Quart,
    load_entries: Callable[[], tuple[list[wi_operations.NotificationEntry], list[dict[str, str]]]],
    publish: Callable[[], None],
    *,
    directory: Path | None = None,
) -> None:
    push = WebPush(directory if directory is not None else default_directory())

    @app.route("/api/web-push", methods=["GET", "POST", "DELETE"])
    async def push_settings():
        try:
            if quart.request.method == "GET":
                return (
                    {"public_key": await asyncio.to_thread(push.public_key)},
                    200,
                    {"Cache-Control": "no-store"},
                )
            if quart.request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
                return {"error": "別のサイトから購読を変更できません"}, 403
            if not quart.request.is_json or (quart.request.content_length or 0) > 8192:
                raise ValueError
            raw = await quart.request.get_data()
            if len(raw) > 8192:
                raise ValueError
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
            endpoint = _endpoint(data.get("endpoint"))
            remove = quart.request.method == "DELETE"
            subscription = None if remove or data.get("check") is True else _subscription(data)
            login = (quart.request.scope.get("atk_session") or {}).get("id")
            saved = await asyncio.to_thread(push.update_subscription, endpoint, subscription, remove=remove, login=login)
            refused = {"refused": saved["refused"]} if saved is not None and "refused" in saved else {}
            return {"subscribed": saved is not None, **refused}
        except ValueError:
            return {"error": "購読情報が不正です"}, 400
        except Exception:  # noqa: BLE001  # HTTP境界。失敗を500の応答へ変換する
            _LOGGER.warning("Web Pushの購読情報を処理できませんでした")
            return {"error": "Web Pushの購読情報を処理できませんでした"}, 500

    @app.get("/wi-push-worker.js")
    async def push_worker():
        # Quartのファイル応答は別スレッドで開くため、開く途中で取り消されるとファイルが残る。  pyfltr: allow-comment
        # 読み込みをスレッドの中で閉じ終えてから応答する。  pyfltr: allow-comment
        script = await read_thread.run(WORKER_SCRIPT.read_bytes)
        return await quart.send_file(
            io.BytesIO(script),
            mimetype="text/javascript",
            cache_timeout=0,
        )

    @app.while_serving
    async def scan_for_new_entries():
        stop = asyncio.Event()

        outcomes: dict[str, object] = {}

        def scan() -> bool:
            """開いている画面が、届くかを調べ直す時かを返す。  pyfltr: allow-comment"""
            nonlocal outcomes
            decided = False
            try:
                decided = push.scan(*load_entries())
            except Exception:  # noqa: BLE001  # 定期走査の境界。失敗を警告に残して継続する
                _LOGGER.warning("Web Pushの通知対象を取得できませんでした")
            try:
                # process-loopなど別のプロセスの送信の結果も、購読の記録から分かる。 pyfltr: allow-comment
                latest = push.outcomes()
            except Exception:  # noqa: BLE001  # 定期走査の境界。失敗を警告に残して継続する
                _LOGGER.warning("Web Pushの購読情報を読めませんでした")
                return decided
            changed = latest != outcomes
            outcomes = latest
            return decided or changed

        async def run():
            while not stop.is_set():
                if await asyncio.to_thread(scan):
                    publish()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=_SCAN_INTERVAL_SECONDS)

        try:
            await asyncio.to_thread(push.public_key)
        except Exception:  # noqa: BLE001  # 鍵を用意できないときはWeb Pushを使えないまま継続する
            _LOGGER.warning("Web Pushの鍵を準備できませんでした")
        task = asyncio.create_task(run())
        yield
        push.stopping.set()
        stop.set()
        await task
