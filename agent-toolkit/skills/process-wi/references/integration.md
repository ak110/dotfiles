# レーンの統合

検収済みレーンの変更を統合先worktreeへ取り込み、計画・WI状態・エージェント向け文書変更一覧を確定する手順を定める。

## 公開担当へ渡す場合

`atk config repos list`で公開担当を、`atk wi process-loop status`で担当の稼働を確かめる。
担当でない常駐と、担当の停止を確認できない会話からの単独起動は、担当が設定済みなら統合の代わりに次を行う。
担当が応答しない時も自動で担当を移さない。
完了したWIが1件もなければ引き渡さない。
未完の理由に応じて続行不能を報告するか、上流待ちなどの項目を差し戻す。
以下は完了分がある時だけ行う。

1. レーン担当は未完のWIの変更を外し、レーンの残り全件を一緒に検証し、実行レビューを収束させる。
   `atk lane report`の`integration_ready`に対象HEAD、検証・レビューの結果、完了分の`wis`を記す。
   担当側で取り込むため`merge: true`とし、`summary`の冒頭に「公開担当へ引き渡し」と未完のWI名（なければ「なし」）を書く。
   統合の事前検査はしない。
2. 同じレーン担当が続けて`atk lane handoff --help`に従い、一時ブランチを1本だけ送ってCIの成功を確かめる。
   pushの拒否と一時ブランチのCIの失敗は自分で直し、変えた分の実行レビューを受けてやり直す（中断したら同じ入力で再開する）。
   成功したら`引き渡し完了`と報告パスを返して終える。
3. オーケストレーターは`引き渡し完了`を受けたら、完了分に同じ`merge_branch`と完全OID・結果が付き、未完分には付かず、全件が一括で`inbox`へ戻ったことを確かめてレーンを回収する。

## 手順

1. `atk wi-processing-lists --help`・`atk lane integrate --help`・`atk lane delete --help`に従い、統合先ブランチへ採用commitを取り込む。
   計画ファイルがある場合は`atk wi-processing-lists checkout`と`commit`で最新化する。
2. 「AWI終了区分」に従ってmanifestを作り、未採用差分が統合範囲へ混ざらないよう切り分ける。
3. 統合前後のHEAD間で`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`を実行し、変更されたエージェント向け文書一覧を返却に含める。

### AWI終了区分

`processed_wis`に入れるWIは次の操作を`commands`へ置く。

- 個別指定なし: `atk wi adopt`か`atk wi reject`。
  `WI:`trailerのあるcommitは、`--commit`を付けなくてもそのWIの`対応commit`に記録される。
  `--commit`は、trailerで見つからない実装commit（trailerのないcommitや、要求を満たした他のWIのcommit）を指す時だけ付ける。
- `<元WI>: 上流待ちで差し戻す・<上流WI>`: `atk wi set-dependencies <元WI> --add <上流WI>`の後に`atk wi return-to-inbox <元WI>`。
- `成果を送らずに戻す`: 今回分のcommitを除き、最後を`atk wi return-to-inbox`とする。
  `hold`はユーザーが置く保留に限る。

次のWIは`commands: []`で`processed_wis`に入れない。

- `終了しない`: 今回は状態を変えず成果も送らない。
- `延期adopt`: 統合前に`agent-toolkit:process-wi/SKILL.md`「反映後の観測と効果記録」の再開記録を保存する。
- `途中成果を送って処理を続ける`: `WI:`付きcommitを含む統合ごとに`partial_continue: true`を付ける。

## 統合の入力と実行

レーン担当は統合の前に、次の入力を自分で決めて統合する（オーケストレーターから入力を受け取らず、統合を別の担当へ任せない）。

- `統合区分`: `マージあり`または`マージなし`などの統合種別。
- `実行レビュー済みHEAD`: 実行レビューが合格した40桁commit OID。
- `計画ファイル名一覧`: 対象計画の保存名一覧（計画なしの場合は空または規定表記）。
- `AWI終了区分`: 対象AWIごとの終了遷移区分（前節）。
- `書込担当一覧`: レーン内で書込を行った担当セッションの一覧（起動時に受けた一覧に、起動後に加わった担当を足す）。
- `完成条件証拠`: 完成条件判定の証拠パス（任意）。
- `プロジェクト固有の公開後の操作の順序`: 公開後操作の順序指定（任意）。

`マージあり`では完成条件達成と必要な変更範囲の検証（`verification_records`の同一tree再利用可）を確認して`atk lane integrate`を実行し、`所有登録`が`phase: finalized`になったことを確かめる。

### 統合の報告

統合の結果は`atk lane report --record <所有登録> --file <報告のJSON>`の`integrated`（`--schema`準拠、`integrated_head`は統合先先端、`head`はレーン先端）で保存する。
`outcome.agent_docs`にはマージありの時だけ統合先worktreeでの`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`のJSON配列を入れ、最終応答には次の形式だけを返す。

```text
統合完了
報告: <atk lane reportが返した報告ファイルの絶対パス>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
