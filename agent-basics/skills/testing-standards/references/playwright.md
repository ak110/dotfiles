# Playwrightのランナーの違い

Playwright TestとPythonバインディングの運用上の違いを示す（[公式ベストプラクティス](https://playwright.dev/docs/best-practices)）。

- 対象ブラウザーはPlaywright Testでは`projects`設定、Pythonではランナーのブラウザー指定とfixtureで定まる。
- pytest-playwrightの`--tracing=retain-on-failure`は標準fixtureだけに適用され自作の`browser.new_context()`には適用されないほか、トレースにはassertion失敗理由が含まれないためランナー出力と対応付ける。
