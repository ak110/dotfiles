---
name: review-session
argument-hint: "[入力]"
description: >
  セッションの振り返り（介入・反復・手戻り・無駄の原因と対策）を実行する時と、振り返りのbatchか
  週次のmeta・research・architecture・ui-sweepを名指しされた時に使う。
---

# セッションの振り返りと改善

## 目的

セッション記録からユーザー介入・手戻り・停滞・無駄なコストの根本原因を特定し、規範の簡素化や決定論的ガードへの置き換えなど実効性のある再発防止策（AWIまたは報告UWI）へ結びつける。
`batch`モードは`agent-toolkit:review-session/references/batch.md`、時間とコスト分析は`agent-toolkit:review-session/references/cost.md`を参照する。
報告形式は`agent-toolkit:review-session/references/report-formats-retrospective.md`を参照する。

## 主な手順

### 一次選別

1. 手動では`atk run-script session-review-prepare`で会話・候補・統計を取得し、出力の1行JSONを保存する。
   `batch`では準備済みの記録を使う。
   表示外も含め`review_index_path`で候補を照合し、`mandatory_candidates`は全件評価する。
2. 軌道修正・差し戻し・繰り返し警告・長時間停滞・高コスト箇所を優先する。
   ユーザーの介入、不適切な確認、不要な手間をかけさせた事象、品質への悪影響、所要時間目標の超過は前例を問わず再発防止策を立てる。
   必要な確認をせずユーザー固有の値を推測し、誤り・未実施・是正を招いた場合も含める。
   必要な確認への回答と、以上に当たらない実害のない軽微な揺れは除く。

### 定義本文の読込の判定

問題が起きた時点より前に該当スキルや役割文書の定義本文が読まれていたかを`session-review-evidence`で確かめ、「未読による不履行」と「読んだ上での誤解釈・過剰複雑さ」を区別する。

### 規範の未適用と目的逸脱

手順の細則違反だけでなく、本来の目的を忘れて形式的な儀式や過剰な確認・ファイル作成に陥った目的逸脱を重点的に洗い出す。

### 原因と対策

- `atk wi grep`・`atk wi show`（監視中項目を含む）で過去の類似対策を照合し、未反映・未適用・範囲不足・適用後の再発を切り分ける。
- 対策は「細則の追記」よりも「複雑な規範の削除・簡素化」または「真に危険な操作だけの機械的ガード」を優先し、新規AWIを起草する場合は`agent-toolkit:draft-wi/SKILL.md`に従う。

手動では分析・必要なAWIの保存・報告本文の確定を終えてから、次のコマンドで処理済み範囲を確定する。
分析の失敗や`unconfirmed_scope`が残れば確定せず、未確認範囲を報告する。

```text
atk run-script session-review-state -- complete --prepared <準備結果JSONの絶対パス>
```

### 週次点検（meta・research・architecture・ui-sweep）

- **`meta`**: 2期間の警告件数（`warning-count`）・継続件数（`continuation-count`）・手戻り（`fix-rework`）・効率（`cost-metrics --batch-observation`）を比較し、効果が薄い規範や悪化傾向の課題を整理する。
  損失の有無とは別に、週次の振り返りで集めた直近7日間の回答や訂正から、同じ条件でユーザーが繰り返した判断を拾う。
  同じ判断を写した記録は一度だけ数え、独立した複数の判断が一致し、反例がない場合だけ、次回に使うルール案を適用条件と根拠付きで週次報告に載せる。
  提案だけで規範を変えず、判断が割れた場合の確認や、必要な承認・権限の確認は続ける。

  私用ホストで `atk run-script weekly-metrics -- --previous <前週開始> --start <対象週開始> --end <終了>` を使う（時差付きISO 8601）。
  接続規範で読める他の私用ホストでは同じ期間に `--sessions-only` を付け、ローカルの集計に各結果を `--remote '<JSON>'` で渡す。
  接続できないホストは `--exclude <ホスト名> <理由>` で示す。
  報告用UWIには採用1件あたりの発話数と採用までの時間の中央値を、母数・内訳・除外理由とともに両週で並べる。
  仕事の環境は対象外と明記し、目標値は置かない。
- **`research`**: `atk run-script research-sources`と一次情報取得で未読の更新履歴やモデル情報を調査し、取り込むべき提案をUWI（既読化は`--mark-read`）へまとめる。
- **`architecture` / `ui-sweep`**: 登録リポジトリの既定ブランチHEADを対象に構造上の負債や画面・E2Eの不整合を点検し、作業ツリーは変更せず報告UWI 1件へ結果をまとめる。

## 注意点

- 記録の照会は`agent-toolkit:query-session-records/SKILL.md`に従い、推測で原因や数値を断定しない。
- 規範への追記を提案する時は、既存の文量を増やさず統合・削減で解決できないかを先に検討する。
