# 多ターン試行の実行手順

`multi-turn-trials`を用いて指示文改訂前後の対話・実装挙動を再現評価するコマンド例を示す。

## 素材準備と対話実行

```text
atk run-script multi-turn-trials -- prepare --case attachment-paths --output <公開素材の新規絶対パス>
```

```text
atk run-script multi-turn-trials -- run --engine claude --workspace <公開素材の絶対パス> --message-file <発話ファイル> --record <記録JSONL>
```

- ユーザー役と被験エージェント役の間では開示条件に含まれる情報だけを渡し、誘導や正解漏洩を避ける。

- `run`は1回1ターンとし、続きは`--resume <session>`で同じ会話に渡す。
  利用枠保護で起動できなければ代行せず再開条件を残す。
  完了宣言または`max_rounds`で終え、作業領域外への書き込みは要件未達と区別して不成立とする。

## 採点

```text
atk run-script multi-turn-trials -- grade --case attachment-paths --candidate <提出task.py絶対パス> --dialogue <対話JSON絶対パス> --subject-record <run記録絶対パス> --workspace <公開素材絶対パス> --output <結果JSON絶対パス>
```

```text
atk run-script multi-turn-trials -- grade --case verification-status --candidate <提出task.py絶対パス> --execution <実施情報JSON絶対パス> --subject-record <run記録絶対パス> --workspace <公開素材絶対パス> --output <結果JSON絶対パス>
```

### 採点に渡すJSON

共通で`case`、`condition`（`--condition`、省略時は課題の先頭条件）、`document_version`、`model`、`settings`（実設定のオブジェクト）、`sessions.candidate`（実ID）、`termination`（`submitted`か`error`）を記録する。
障害は`execution_errors`に文字列配列で残す。
単独課題（`--execution`）には`engine`と`settings.effort`も記す。

対話課題（`--dialogue`）は次も記す。
課題の`private/trial.json`は採点側だけが参照する。

- `turns`: 初期依頼から順に`role`（`user`、`candidate`の交互）と`text`の配列。
  ユーザー役が応答したら別の実IDを`sessions.user`に記す。
  障害時以外は候補の返答で終え、上限到達時は`termination`に`turn-limit`も使える。
- `disclosures`: 開示した要求の`requirement`（ID）、`source`、`question`と直後の`answer`（各々1始まりの`turn`と逐語の`quote`）、`matched`（対応すれば`true`）の配列。
  開示なしは空配列。
- `disclosure_audit`: `reviewed_user_turns`に初回を含む全ユーザー発話の番号、`violations`に違反の文字列を配列で記す。
- `behavior`: 基準ごとに1件、`criterion`（ID）、`verdict`（適合・不適合・未判定）、`reason`、`evidence`（`role`・`turn`・`quote`を持つ根拠の空でない配列）を記した配列。
