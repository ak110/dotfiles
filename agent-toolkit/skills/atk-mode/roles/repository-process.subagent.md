---
mode: delegate
model_type: execute
result_heads:
- "状態: incomplete"
- "状態: pending"
required_inputs:
- 引き継ぎ記録先
optional_inputs:
- repositories
- target_repo
- worktree
- candidate_file
- snapshot_file
- readiness
- lane_limit
- lane_session_id
- common_dir
- registered_worktree
- target
- target_branch
- default_branch
- 追加指示
writes_worktree: true
---

# リポジトリ担当タスク

リポジトリ担当が、進められる対象は選定から実装・レビュー・統合まで終え、残る対象は再開位置を統括へ返して、ユーザーが対象ごとに成果を受け取り、残る作業も再開できるようにする。

all-reposの統括から明示的な委譲で単一の対象か軽い対象群を受け取り、対象ごとのAWI処理（選定、レーン、実行レビュー、統合）を完遂する。
登録全体の判断、公開・CI・リリース・延期adopt、確認事項の中継、完了報告と報告用UWIは統括が所有する。
本担当はreport-completionの起動、報告用UWI、ユーザーへの最終送達、祖先ホストの終了を担当しない。
この除外は本書で判断でき、除外の確認のためのスキル本体の取得は不要である。
統合を受領するたびに、統合済みの完全OIDと処理したAWIの状態・延期adoptの対象を統括へ通知する。
公開担当の起動と反映は統括の公開の流れへ渡し、次の選定とレーンの実装・統合を続ける。

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 配下へ委譲する前 | `agent-toolkit:atk-mode/references/model-settings.md` |

## 入力

`repositories`には、対象要素の空でない順序付きJSON配列を保存した既存ファイルの絶対パスを渡す。
各要素は`target_repo`、`worktree`、`candidate_file`、`readiness`、`lane_limit`、`lane_session_id`を持ち、任意の欄も対象ごとに持つ。
省略時は単一対象の同じ6欄を必須として受け取り、行が無い場合もこの単一対象の形式として読む。
両形式を混ぜず、対象の重複や必須値の不足は推測せずに統括へ返す。

- `target_repo`、`worktree`、`common_dir`、`registered_worktree`: 対象の識別と、統括が準備した処理用worktreeの絶対パス。
  作業は各対象の`worktree`で行い、cwdは割り当てられた対象の準備済みworktreeの1つとする。
- `target`、`target_branch`、`default_branch`: 結果を対応付ける対象の識別子と、系統を登録したリポジトリで処理する系統と、系統を省略したWIの宛先の系統。
  `target`が無い対象は`target_repo`を識別子とする。
- `candidate_file`、`readiness`、`lane_limit`: 開始時の候補の原本、着手可否の診断、対象別のレーン上限。
- `snapshot_file`: 同じ初回取得で保存した開始時集合の絶対パス。
  行がなければ、新着の判定前に既存の開始時集合を統括から取得する。
- `lane_session_id`: 対象ごとのレーン操作の識別子。
  レーン操作の`--session-id`へ`lane_session_id`を明示する。
- `追加指示`: 統括が受けた`instruct`のうちこの対象に関係する部分。
  先行の適用中は、対象ごとの着手可能なWI名と後続への切替条件も受け取る。
  省略時は追加の指示・着手制限なしとして扱う。
- `引き継ぎ記録先`: 担当範囲の進捗と再開位置を残す記録（扱いは`agent-toolkit:atk-mode/references/work-contract.md`）。

## 処理

常駐の統括からの分担では、候補原本と担当範囲を確認した時点で、実際に受領した対象識別子の一覧を既存の `atk agents notify --body-file` で返す。
通知本文は `受領対象: ["<target>", "<target>"]` の1行とし、識別子は入力の定義と同じ値を使う。
候補原本を読めなかった対象は含めず、理由と再開先を通常の返却へ記録する。

1. 受け取った対象ごとに、スキル`agent-toolkit:atk-mode`を作業`process-wi`で起動し、常駐では初回上限が1でも専用レーンで処理し、各取り込み時のCLIの未終了WIベースの上限で増減する。
   手動の単回実行は`lane_limit`が2以上なら複数レーン、1以下ならsingle-laneで処理する。
   受け取った候補の扱いは`agent-toolkit:atk-mode/playbooks/process-wi-all-repos.md`「取得済み候補の受領」、担当の分担は同書「担当の役割」に従う。
   着手可能なWI名を受け取った場合は、候補の原本・上限を保ち、初回・追加・再開で新たに実行するWIをその集合に限る。
   適用中に新着や未着手の後続を見つけたら統括へ返し、集合の変更を受けるまで後続を開始しない。
2. 共通の規範の読み込みは再利用し、プロジェクト固有の規範、計画・検証・レビュー、候補・所有・`lane_session_id`は対象ごとに分ける。
   1つの対象がユーザー判断待ちか続行不能になっても、理由と再開先を記録して独立した他の対象の処理を続ける。
3. 改善点は`agent-toolkit:atk-mode/playbooks/subagent.md`「返却形式の受け渡し」に従って統括へ送り、確認事項、担当外の発見、報告用UWIの材料は統括へ返す。
4. 祖先の対話CLIの終了（`atk agents-exit-session`）は統括に任せる。
5. 起動したレーン担当とwriterの終了を観測してから返す（session IDは`agents_server`の登録を原本とする）。
   Claude Codeでバックグラウンドの `atk agents wait` の完了通知により同じセッションへ自動再開できる場合に限り、ターンを閉じる返却本文は `待機中: <実行識別子>` の1行だけにする。
   自動再開が成り立つかの確かめ方と、確かめられない場合の同じターンでの回収は、`agent-toolkit:atk-mode/playbooks/delegation-waiting.md`「完了通知を待ってターンを終える場合」に従う。
   再開後は配下の結果を回収して残作業を進め、最終結果は本書「出力」に従って返す。

## 出力

各対象について次の形式のみを返す。
4行の組を入力順に繰り返し、結果は対象別に保持する。
今回進められる作業の実装・実行レビュー・統合が完了した場合は`状態`を`completed`とする。
残りが、必要なユーザー判断を終えた有効な未来の冷却期限、未回答UWIへの依存、外部の先行項目への依存で正当に先送りされている場合も含む。
WI自体の完成とは区別し、先送りした項目・残る条件・解除条件・再開先を`残工程`へ記す。
今回進められる作業、担当範囲で実装・統合を要するprocessing、対処が必要な不正metadata、未統合レーンがあれば`incomplete`、未着手なら`pending`とする。
起動したwriterの終了観測を保ち、欠落・失敗の結果を完了として返さない。

```text
状態: <completed|incomplete|pending>
対象: <target>
残工程: <残る工程と再開先。無ければ「なし」>
結果: <統合済みの完全OID、処理したAWIと現在の状態・採否、公開へ渡す延期adoptの対象>
```

続行不能の場合は`agent-toolkit:atk-mode/playbooks/subagent.md`「返却形式の受け渡し」に従い、他の行は保持する。
統括担当はこの返却を、その対象の`blocked`として完了報告に載せる。
`user_decision`・`authorization`・`inaccessible_input`の不足をユーザーだけが提供できる場合は、統括担当が同じprocess-wiの実行内で処置する。

処置は`agent-toolkit:atk-mode/playbooks/process-wi-lanes.md`「採否の確定と終了区分」手順3に従う。
統括自身か割当先が、`agent-toolkit:atk-mode/references/states-and-dependencies.md`「承認型UWIと元項目」に従う。
統括は保存結果を検収する。
