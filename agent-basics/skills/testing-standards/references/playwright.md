# Playwrightのランナーの違い

- [Playwrightの公式ベストプラクティス](https://playwright.dev/docs/best-practices)にはロケーター、アサーション、分離と診断の機能が載っている。
- Playwright Testの対象ブラウザーは`projects`で定まり、Pythonではランナーのブラウザーの選択とfixtureで定まる。
- pytest-playwrightの`--tracing=retain-on-failure`は標準fixtureで働き、自作の`browser.new_context()`には適用されない。
  ブラウザーのトレースにはassertionは含まれない。
