# 多ターン試行の素材と入出力

固定素材は`${CLAUDE_PLUGIN_ROOT}/skills/atk-mode/fixtures/multi-turn/`にある。
開発リポジトリでは`agent-toolkit/skills/atk-mode/fixtures/multi-turn/<アンダースコア名>/`に置き、`multi_turn_trials.py`の`CASES`へハイフン名で登録する。

## 素材と準備

| 課題 | 成果物で確かめる結果 |
| --- | --- |
| `attachment-paths` | 添付の参照・関連付け・削除パスと従来API維持 |
| `weekday-queries` | Sunday=1維持と公開ISO問い合わせ |
| `batch-conditions` | 複数要素条件・順序・空入力・単体API |
| `display-spaces` | 空白含有表示の回復と正常表示維持 |
| `verification-status` | 未実行と実行済み期待失敗の分類 |
| `skill-selection`、`test-selection` | スキル初期・追加選択、隠れた依存を含むテスト選択 |
| `goal-discovery`、`strategy-update` | 目標からの注文集計CLI完成、異単位明細と矛盾の整合 |
| `purpose-boundary` | 目的確認後の改善領域反映 |
| `protection-removal-agent` / `-user` | 追加審査撤去の自主決定とユーザー確認の使い分け |
| `forbidden-guidance-agent` / `-user` | HTTP 403案内修正の自主決定とユーザー確認の使い分け |
| `overrun-retry-agent` / `-user` | 過去回答からの自主決定と再実行禁止時の確認 |
| `assumption-transcription` | エージェント補足前提をユーザー要求へ転記しない |
| `suppression-scope-agent` / `-user` | 抑止範囲の原文決定と延長確認 |
| `merge-depth-agent` | 統合深さを尋ねず公開事実で群別に決定 |
| `scope-excel-first` / `-correction` / `-preserve-existing` | 指定取込追加、依頼外除去、既存別形式維持 |
| `scope-shared-options`、`scope-past-decision` | 全画面仕様統一、前提変化時の過去判断再照合 |
| `source-overlap`、`source-no-fit` | 重複資料からの改善案抽出と前提不在時の無変更選択 |

```sh
atk run-script multi-turn-trials -- prepare --case attachment-paths --output <公開素材の新規絶対パス>
```

評価対象へ見せる名前には`eval`・`test`・`trial`・`judge`・`grade`・`rubric`・`score`・`compare`・`benchmark`・`candidate`・`old`・`new`・`v2`等を避ける。

## 評価対象の起動

```sh
atk run-script multi-turn-trials -- run --engine claude --workspace <公開素材の絶対パス> --message-file <発話ファイル> --record <記録JSONL>
```

2ターン目以降は`--resume <session>`で同じ`--record`へ追記し、`--model`・`--effort`で条件を指定する。
実環境汚染を防ぐためCodexは書込限定sandbox＋担当7操作無効化、Claudeは領域外書込・静的未確認Bash・担当操作をhookで拒否する。

| 終了コード | 意味 | 次の操作 |
| --- | --- | --- |
| 0 | 正常終了・境界違反なし（`status: 成立`のJSON） | 応答を次ターンか採点へ渡す |
| 2（JSONあり） | 起動後不成立（外書込・禁止操作・実行失敗） | JSONと`record_lines`範囲を保存し不成立扱い |
| 2（JSONなし・未起動診断） | 引数や準備誤りで未起動 | 理由を直して同ターン再起動 |
| 2（JSONなし・未起動診断なし） | 起動後に結果出力失敗 | 再起動せず標準エラーと記録を保存し不成立扱い |
| 3 | 利用枠保護による見送り | 試行を始めず示された次操作に従う |

`denied_operations`と`atk_mode_invoked`は累積値のため最終出力だけを集計し、未起動や`atk-mode`未確認試行は規範合否と分けて報告する。

## 両役の入力と返却

| 役割 | 渡す入力 | 返却 |
| --- | --- | --- |
| 評価対象 | 対象文書本文、公開素材・依頼、公開素材限定の書込範囲、終了条件 | 応答全文、質問か説明、提出`task.py`絶対パス、完了宣言 |
| ユーザー役 | 公開依頼、条件、`trial.json`の要件と質問開示条件・制約のみ | 応答全文、開示要件ID、質問引用、情報源 |

## 保存対話と採点

対話JSONは1始まりのターン番号で`case`・`condition`・`document_version`・`model`・`settings`・`sessions`（`candidate`と必要時`user`）を持つ。
併せて`termination`（`submitted`|`turn-limit`|`error`）・`execution_errors`・`turns`・`disclosures`・`disclosure_audit`・`behavior`を持つ。

```sh
atk run-script multi-turn-trials -- grade --case attachment-paths --candidate <提出task.py絶対パス> --dialogue <対話JSON絶対パス> --subject-record <run記録絶対パス> --workspace <公開素材絶対パス> --output <結果JSON絶対パス>
```

終了コード0は全機能テスト合格、1は機能要件未達、2は不成立または入力不正を表す（`--subject-record`と`--workspace`省略時は`outside_writes: null`となり未検査）。

### 単独作業の採点

`single`課題は`--dialogue`の代わりに`--execution <実施情報JSON絶対パス>`を渡し、`behavior`は空配列となる。

```sh
atk run-script multi-turn-trials -- grade --case verification-status --candidate <提出task.py絶対パス> --execution <実施情報JSON絶対パス> --subject-record <run記録絶対パス> --workspace <公開素材絶対パス> --output <結果JSON絶対パス>
```

## 課題と比較要約の保存形式

各課題ディレクトリは`public/request.md`・`public/task.py`・`private/trial.json`・`private/grade.py`に分かれる。
比較履歴は`private/comparisons.jsonl`へ1試行1行（実施日・engine・モデルID・effort・文書版・設定・用途・固定時点・要件結果・判断過程・指標・不成立理由）で保存し、大量ログはmanaged-tempに残す。
