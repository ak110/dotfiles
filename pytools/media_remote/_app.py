import json
from collections.abc import Callable
from urllib.parse import urlsplit

import quart

from pytools.media_remote import _assets, _keys

COOKIE_NAME = "mrt"
COOKIE_MAX_AGE = 365 * 24 * 60 * 60


def create_app(token: str, send_key: Callable[[str], None] | None = None) -> quart.Quart:
    """メディアリモコンのQuartアプリを生成する。

    `send_key`を差し替えるとテストやドライランで実キー送出を回避できる。
    `None`のとき`_keys.send_key`を使う。
    """
    app = quart.Quart(__name__)
    actual_send_key = send_key if send_key is not None else _keys.send_key

    @app.before_request
    async def _auth() -> quart.Response | None:
        # `/icon.svg`等の静的資産も含めて全経路をトークン認証配下に置く。
        # クエリ`?t=`はホーム画面追加用の初回URL、Cookie`mrt`はその後の常用経路。
        provided = quart.request.args.get("t") or quart.request.cookies.get(COOKIE_NAME)
        if provided != token:
            message = "認証が切れています。PCでdotfiles-media-remote urlを実行し、表示されたURLを開いてください。"
            if quart.request.method == "GET":
                # 開き直した画面そのものになるため、スマートフォンで縮小されない形で返す。  pyfltr: allow-comment
                message = _assets.MESSAGE_HTML.format(message=message)
            return quart.Response(message, status=401)
        # 同じPCの別のポートで開いた画面からの操作は、CookieのSameSiteでは断れない。  pyfltr: allow-comment
        # 平文のHTTPではブラウザーがSec-Fetch-Siteを付けないため、OriginとHostを比べる。  pyfltr: allow-comment
        origin = quart.request.headers.get("Origin")
        if origin is not None and urlsplit(origin).netloc != quart.request.host:
            return quart.Response("別のサイトからは操作できません。Media Remoteの画面を開いて操作してください。", status=403)
        return None

    @app.after_request
    async def _refuse_embedding(response: quart.Response) -> quart.Response:
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        return response

    @app.get("/")
    async def index() -> quart.Response:
        response = quart.Response(
            _assets.INDEX_HTML,
            content_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

        if quart.request.args.get("t") == token:
            response.set_cookie(
                COOKIE_NAME,
                token,
                max_age=COOKIE_MAX_AGE,
                httponly=True,
                samesite="Lax",
            )
        return response

    @app.get("/manifest.json")
    async def manifest() -> quart.Response:
        body = json.dumps(_assets.build_manifest(), ensure_ascii=False)
        return quart.Response(
            body,
            content_type="application/manifest+json; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/icon.svg")
    async def icon() -> quart.Response:
        return quart.Response(
            _assets.ICON_SVG,
            content_type="image/svg+xml; charset=utf-8",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.post("/api/key/<name>")
    async def api_key(name: str) -> quart.Response:
        if name not in _keys.VK_CODES:
            return quart.Response("unknown key", status=404)
        actual_send_key(name)
        return quart.Response(status=204)

    return app
