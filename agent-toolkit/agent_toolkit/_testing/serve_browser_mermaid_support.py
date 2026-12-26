import gzip
import hashlib
import re
from pathlib import Path

import playwright.async_api

# 更新時はnpmのmermaidの`package/dist/mermaid.min.js`がCDNと同じSHA256か確かめ、gzip -n9で圧縮する。
# LICENSE、下のバージョンと展開後のSHA256、`.pre-commit-config.yaml`の除外パスも更新する。 pyfltr: allow-comment(連動先)
_VERSION = "12.0.0"
_SHA256 = "28fca7ae6ebc7ed7bb63bde63136a74bfef14f296a57e403657eeb8b32836073"
MERMAID_CDN_URL = f"https://cdn.jsdelivr.net/npm/mermaid@{_VERSION}/dist/mermaid.min.js"
_BUNDLE = Path(__file__).resolve().parents[3] / "testdata/mermaid" / f"mermaid-{_VERSION}.min.js.gz"


async def route_mermaid(page: playwright.async_api.Page) -> None:
    bundle = gzip.decompress(_BUNDLE.read_bytes())
    digest = hashlib.sha256(bundle).hexdigest()
    if digest != _SHA256:
        raise ValueError(f"{_BUNDLE}の展開後のSHA256が一致しません。期待値: {_SHA256}、実測値: {digest}")

    async def respond(route: playwright.async_api.Route) -> None:
        if route.request.url != MERMAID_CDN_URL:
            await route.abort()
            return
        await route.fulfill(
            content_type="text/javascript",
            headers={"Access-Control-Allow-Origin": "*"},
            body=bundle,
        )

    await page.route(re.compile(r"^https://"), respond)
