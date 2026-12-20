---
name: process-wi
argument-hint: "[single-lane|all-repos]"
description: >
  ユーザーか`atk run-skill`が`process-wi [single-lane|all-repos]`を名指しした時に、
  対象リポジトリのAWIを選定から実装・レビュー・公開まで自律モードで進める。レーン担当として起動された時も使う。
---

# AWIの自律処理

## 目的

対象リポジトリ（`single-lane`は1レーン直列、`all-repos`は登録済み全リポジトリ横断）のAWIを選定工程・レーン工程・公開工程の3工程にわたり実装・独立検収・統合・公開まで滞りなく進め、検証済みの変更を公開先へ届ける。
選定と配分は`agent-toolkit:process-wi/references/selection.md`、レーン統合は`agent-toolkit:process-wi/references/integration.md`を参照する。
公開時のCI記録は`agent-toolkit:process-wi/references/publishing.md`、Copilot監査は`agent-toolkit:process-wi/references/review-audit.md`を参照する。
`lane-run`の下調べ・実装は`agent-toolkit:process-wi/references/lane-run/reader.md`と`agent-toolkit:process-wi/references/lane-run/worker.md`に置く。
`lane-run`の検収は`agent-toolkit:process-wi/references/lane-run/reviewer.md`に置く。

## 主な手順

### オーケストレーターの手順

#### 選定

`atk wi list --help`の選定例と`atk run-script pick-wi-check`を使い、依存解消済みで処理可能なAWIを取得し、保留中・質問回答待ち・前提未成立の項目を除外して着手対象を定める。
`atk config repos list`で複数ブランチ系統を持つリポジトリは系統ごとに候補取得から公開検収までを揃える。

#### レーン分けと配分

常駐は公開担当の場所だけが、会話からの起動では担当が未設定か担当の常駐の停止を確認できた時だけが、マージ用AWIの選定・統合・公開へ進む。
それ以外は通常のレーンを`agent-toolkit:process-wi/references/integration.md`の手順で担当へ渡す。
公開できる時は回答済みのUWIに続いてマージ用AWIを先に割り当て、ほかのAWIは1レーンに8〜12件ずつまとめる。
書き込み範囲が重なるAWIは同じレーンへ束ねると競合が減るが、重なりを理由に割り当てや統合を待たせない（基準と理由は`agent-toolkit:process-wi/references/selection.md`「レーン分けと配分」）。
単一AWIの軽微な変更は計画なしで進め、複数AWIを束ねるレーンや複雑な変更でのみ処理対象WI一覧を作成する。

#### 進行の観測

レーン担当からは`atk lane report`と`atk agents wait`等で相の区切り（`計画作成完了`・`計画なし準備完了`・`統合準備完了`・`統合完了`）を受け取る。
停滞や続行不能（`blocked`）が起きた時は記録を確認して継続・交代・差し戻しを判断する。

#### 監査担当のDependabot判定

公開前または定期点検でDependabot等の自動PRやCopilotレビュー指摘がある場合は、監査担当（`copilot-review-audit`等）の結果を確認し、重大な互換性破壊や脆弱性がなければ統合・公開対象へ含め、問題があれば修正AWIまたは保留へ分ける。

#### 統合の許可（オーケストレーター）

統合できない場所では`integration_ready`の引き渡し報告を受け取り、`統合許可`を送らずに`agent-toolkit:process-wi/references/integration.md`「公開担当へ渡す場合」に従って`atk lane handoff`を実行する。
統合できる場所では次の手順を使う。
レーン担当から`integration_ready`（実行レビュー収束と`atk lane integrate --check-only`通過済み）の報告を受けたら、他レーンの統合順序や公開待ちとの競合を確認した上で`統合許可`を送る。
待つほど競合が増える変更を、重なるほかの変更より先に統合する。
オーケストレーター自身はレーン内の`atk wi adopt`を直接実行せず、統合を担うレーン担当またはレーン担当の手順に委ねる。

#### 公開の時機と単位（オーケストレーターの判断基準）

すでに統合した変更は元の場所で公開まで済ませてから担当を移す。
統合済み変更がまとまった時点等で、`atk run-script check-lane-publication`により未処置WIや未統合差分の不在を確認する。
確認後に公開担当（`publication`）または`atk run-script publish-candidate`で公開を進める。

### レーン担当の工程

1. **着手と詳細化**: 計画の直前（計画を省く時は実装前）に未処置のWIへ`atk wi start-processing`を実行し、割り当てた会話から所有を引き継いで`atk wi show`で最新本文を読む。
   `inbox`のままなら先に`atk wi list`で確認し、冷却期限・未回答のUWI・別リポジトリの先行などの待ちがあれば着手も計画もせず、割り当てに残して理由を委譲元へ伝える。
   複数AWIや設計整理が必要な場合のみ`agent-toolkit:write-plan/SKILL.md`で計画を作る（単一AWIは`計画なし準備完了`またはそのまま実装へ進んでよい）。
2. **計画の報告**: `所有登録`があるレーンでは`plan_ready`を報告し、オーケストレーターから`実装開始`（または`実装なし`）を受けてから次へ進む。

#### 3. 実装

`agent-toolkit:implement/SKILL.md`と`agent-toolkit:verify-changes/SKILL.md`に従い変更と検証（非対応OSでは静的確認のみ、テスト合否はCI判定）を実施する。
変更は`agent-toolkit:commit-changes/SKILL.md`に従い論理単位ごとにcommitする。
検証結果は引き継ぎ記録またはWIの検証結果節の1か所へ現行結論だけを記録し、独立した`exec-review`（UIや規範変更では該当レビューも）が未解決指摘0件に収束するまで修正を繰り返す。

#### レーンの統合

統合できない場所では`agent-toolkit:process-wi/references/integration.md`「公開担当へ渡す場合」の手順1で`integration_ready`を報告して終える。
次の統合手順は行わない。
実行レビュー収束後に`atk lane integrate --check-only`を通し、`integration_ready`を報告して`統合許可`を受ける。
その後`atk lane integrate --reviewed-head <承認HEAD>`（または`lane-integration`委譲）で統合し、対象AWIの状態を確定させる。

### 公開担当の手順

`agent-toolkit:publish-changes/SKILL.md`とプロジェクト固有の公開手順に従い、push前の最終検証、push、CI待機、リリースや稼働反映確認までを一貫して完了させる。
公開・反映・検証の再開にユーザー自身の操作が要る時は、公開担当もレーン担当も`external_wait`の「続行できない理由」に`ユーザー操作依頼: <対象ホスト・操作・解除の確認方法・再開位置>`を記す。
レーンの`blocked`報告では同じ欄を`blocker.detail`に含める。
受け取ったオーケストレーターは`agent-toolkit:process-loop/SKILL.md`の操作依頼UWIの手順でそのturnに通知する。

#### CI修正

公開または待機中にCI失敗が見つかった場合は、失敗ログの原本から原因を特定し、フレークでない不具合は修正commitと再検証・独立コンテキストレビューを経て再度CIを通す。

#### 反映後の観測と効果記録

自然に起きる出来事の観測はレーンで待たず、再確認の条件をWIに残してレーンを空ける。
反映後の稼働観測や事後検証が完成条件に含まれるAWIは、観測結果を確認してWIまたは効果記録へ追記し、即時解消できない異常があればロールバックまたは後続AWI起票で対処する。

## 注意点

### 処理中の取り込みと追加

- 処理中に見つけた不具合は、処理中の変更が原因か、残る工程の判断や成果に影響するかを確かめる。
  変更が原因なら同じレーンで直し、範囲外なら`atk agents notify`で報告し、メインが`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」で扱う。
- ユーザー確認が必要な事項は確認UWIを登録して該当WIに依存を設定し、`atk wi return-to-inbox`または`hold`へ戻して他レーンの進行を止めない。
- `all-repos`実行時も対象別の結果は完了報告へ直接まとめ、読み手のいない中間結果ファイルを作らない。
- セッション終了時は起動した委譲先を`atk agents wait`と`stop`で回収し、通常の`run-skill`セッションは`atk agents-exit-session`で資源を解放する（`process-loop`オーケストレーターはスーパーバイザーの交代管理に任せる）。
