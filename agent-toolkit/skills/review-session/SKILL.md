---
name: review-session
argument-hint: "[入力]"
description: >
  セッションの振り返り（介入・反復・手戻り・無駄の原因と対策）を実行する時と、振り返りのbatchか
  週次のmeta・research・architecture・ablationを名指しされた時に使う。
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
   ユーザーの介入、不適切な確認、不要な手間をかけさせた事象、品質への悪影響、所要時間目標の超過は前例を問わず再発防止策を必ず検討する。
   AWIにするかは`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」で決め、見送りは理由を残す。
   必要な確認をせずユーザー固有の値を推測し、誤り・未実施・是正を招いた場合も含める。
   必要な確認への回答と、以上に当たらない実害のない軽微な揺れは除く。

### 定義本文の読込の判定

問題が起きた時点より前に該当スキルや役割文書の定義本文が読まれていたかを`session-review-evidence`で確かめ、「未読による不履行」と「読んだ上での誤解釈・過剰複雑さ」を区別する。

### 規範の未適用と目的逸脱

手順の細則違反だけでなく、本来の目的を忘れて形式的な儀式や過剰な確認・ファイル作成に陥った目的逸脱を重点的に洗い出す。

### 原因と対策

- `atk wi grep`・`atk wi show`（監視中項目を含む）で過去の類似対策を照合し、未反映・未適用・範囲不足・適用後の再発を切り分ける。
- 対策は「細則の追記」よりも「複雑な規範の削除・簡素化」または「真に危険な操作だけの機械的ガード」を優先し、新規AWIを起草する場合は`agent-toolkit:draft-wi/SKILL.md`に従う。

手動でAWIを登録する時は、登録の間に何をしているかをユーザーが分かるよう、保存の前に`## 振り返り結果の予告`で原因と対策をすべて示す。
予告どおりに終われば、最後の報告は完了の旨と登録したAWIの一覧だけにする。

手動では分析・必要なAWIの保存・報告本文の確定を終えてから、次のコマンドで処理済み範囲を確定する。
分析の失敗や`unconfirmed_scope`が残れば確定せず、未確認範囲を報告する。

```text
atk run-script session-review-state -- complete --prepared <準備結果JSONの絶対パス>
```

### 週次点検（meta・research・architecture・ablation）

モードで起動した担当は、着手前に`agent-toolkit:review-session/references/weekly.md`を全文読み、「どのモードでも守ること」と該当する節に従う。
個別のセッションを対象にする「一次選別」は行わない。

## 注意点

- 記録の照会は`agent-toolkit:query-session-records/SKILL.md`に従い、推測で原因や数値を断定しない。
- 規範への追記を提案する時は、既存の文量を増やさず統合・削減で解決できないかを先に検討する。
