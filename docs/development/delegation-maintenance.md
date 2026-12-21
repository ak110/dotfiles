# 委譲の保守資料

委譲の仕組みを保守する人だけが使う事実をまとめる。
エージェントが作業中に読む規範（`agent-toolkit:delegate/references/model-settings.md`など）からは外している。
設計の理由は[OpenCode CLI backend](design-agents-server-engines.md#opencodeのbackend)と[工程別モデル設定と待機](design-workflow-models-waiting.md)にある。

## OpenCodeのターン起動

- OpenCodeの各ターンは`opencode run --format json --auto`で実行し、モデルを`--model`、effortを`--variant`、継続するセッションIDを`--session`へ渡す。
- 委譲先へ届ける起動の本文、ユーザーの規範、plugin rootはプロンプトの本文へ渡し、必要なスキルは同じrootから読み込ませる。
- 実行中のターンへの追加の入力は、そのターンの終了を待ってから同じID宛てに送る。
- `orchestrate_model`には、保存値と環境変数のどちらでもOpenCodeを指定できない（`atk config`が拒否する）。
