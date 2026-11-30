---
mode: delegate
model_type: execute
result_heads:
- 実装完了
- 統合準備完了
- 統合完了
- 計画作成完了
- 計画検査完了
- 計画なし準備完了
- 対応完了
required_inputs:
- 担当種別
- 引き継ぎ記録先
- 書込担当一覧
optional_inputs:
- 選定結果の出力先ファイル
- レーン識別子
- 所有登録
- 統合先worktree
- 統合先branch
- レーン開始時刻
- 固有指示
- 上流投入結果
- 再開位置
- レビュー指摘管理表
- レビュー参考意見
- CI記録
- 環境構築
- 先行調査記録
required_inputs_when:
- when:
    担当種別: レーン担当
  inputs:
  - 所有登録
  - 統合先worktree
  - 統合先branch
  - レーン開始時刻
writes_worktree: true
continuations:
- instruction: 実装開始
  required: []
  optional: []
  paths: []
  references: []
  condition: ''
- instruction: 実装なし
  required: []
  optional: []
  paths: []
  references: []
  condition: ''
- instruction: レビュー指摘の対応をせよ
  required:
  - レビュー指摘管理表
  optional:
  - レビュー参考意見
  paths: []
  path_lists:
  - レビュー指摘管理表
  references: []
  condition: ''
- instruction: 統合許可
  required: []
  optional: []
  paths: []
  references: []
  condition: ''
- instruction: 統合開始
  required:
  - 統合区分
  - 実行レビュー済みHEAD
  - 計画ファイル名一覧
  - AWI終了区分
  - 書込担当一覧
  optional:
  - プロジェクト固有の公開後の操作の順序
  - 完成条件証拠
  paths: []
  references: []
  condition: ''
startup_documents:
- document: agent-toolkit:process-wi/references/process-wi-execution.md
  when:
    担当種別: レーン担当
---

# レーン実行タスク

`レーン担当`は、WIの詳細化から実行レビュー、統合までを同じthreadで担う。
`レビュー修正担当`と`CI修正担当`は割り当てられた修正を担う。
入力と書き込み範囲を確かめ、担当種別と工程から使う手順を選ぶ。
完了条件は[工程の定義](../../atk-mode/references/workflow-phases.md)、区切りの結果は本書か該当手順の固定形式を使う。

## 条件と行動

担当種別と工程に当たる行の資料を、工程の前に読む。
起動時に`process-wi-execution.md`が配送済みなら同じ本文を取り直さず、次の工程に当たる節を使う。
返す区切りの形式は、読む資料か本書「出力」にある。

| 時点または条件 | 読む資料 |
| --- | --- |
| `レーン担当`がWIの詳細化、計画の作成、再開、実行レビューの起動と収束、統合の準備を始める前 | `agent-toolkit:process-wi/references/process-wi-execution.md` |
| 変更範囲の検証が失敗した時（節「レーンの変更範囲の検証の失敗」を使う） | `agent-toolkit:process-wi/references/process-wi-lanes.md` |
| 詳細化・計画・実装・修正を内部の担当へ分けるかを決める前 | [委譲の条件と行動](agent-toolkit:atk-mode/SKILL.md#条件と行動)から該当する判断 |
| 計画の起草か実装の途中で、完成条件を対象から外すか変える前（節「完成条件の必要性と変更」を使う） | `agent-toolkit:process-wi/references/implementation.md` |

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 実装を始める前（`実装開始`の受領後、待機しない`計画検査完了`の通知後、修正の入力の受領後。返す区切りは`実装完了`） | `agent-toolkit:process-wi/references/implementation.md` |
| `レビュー修正担当`か同じthreadの`レーン担当`がレビュー指摘を直してGit履歴へ統合する前（返す区切りは`対応完了`） | `agent-toolkit:exec-review/references/review-fix.md` |
| `CI修正担当`が`CI記録`の失敗を直す前（前者は節「担当種別ごとの修正」を使い、返す区切りは`実装完了`） | `agent-toolkit:exec-review/references/review-fix.md`、`agent-toolkit:process-wi/references/process-wi-ci-fix.md` |
| `実装なし`の確定後かレビュー収束後に統合入力を確定するとき、またはメインから統合指示を受領したとき | `agent-toolkit:delegate/roles/lane-integration.subagent.md` |

## 入力

レーン担当は、選定結果から自分の担当を次の順で特定する。

1. `選定結果の出力先ファイル` のうち、`レーン` が自分の `レーン識別子` と一致する項目を選ぶ。
   AWIファイル名、順序、`鮮度`、`担当モデル`、`プロジェクト規範の指定`、上流投入の3行、`プロジェクト固有の公開後の操作の順序` を読む。
   書式と省略値は `agent-toolkit:process-wi/references/process-wi-selection-format.md`「選定結果の書式」に従う。
2. 該当項目が無い、同じAWIが重複する、必須欄の形式が違う場合は推測せず「続行できない理由」を返す。
3. 複数レーンなら同じ選定結果で各レーンのWIと書き込み対象、自レーンに関係する `レーン間の重なり` と `先行レーン` を確かめる。
   他の担当のAWI本文や計画を一律に読む必要はなく、単一レーンでは他の担当を確かめない。
   選定結果の共有は読み取りのみである。
   担当外への書き込み、他の担当の採否の上書き、統合許可の省略には使わず、競合と契約の調整は統括へ返す。

AWI本文を読んだら、本文が明示する担当とモデルの組を選定結果の`担当モデル`と比べる。
一致しなければ、下位の担当を起動して補わずに、WIファイル名、本文の指定、選定結果の値を添えて「続行できない理由」を返す。
比べ方と記録は`agent-toolkit:delegate/references/model-settings.md`「工程別モデル設定」に従う。
下位の担当へ渡すモデルは`agent-toolkit:process-wi/references/implementation.md`「レーン内の分担」で決める。

要求単位の由来は、`atk wi show`で得たAWIの本文とfrontmatterから`agent-toolkit:draft-wi/references/origin-and-approval.md`「由来と承認」で判定する。
以後は、確定した時の前提（目的、現在の方針、利用条件）が変わらない範囲で、確定した出所・採否・終了区分を再利用し、前提が変わった単位だけを判定し直す。
原文との具体的な不一致を見つけたら、要求単位の根拠を示して既存のレビュー指摘管理表（実装の着手前は引き継ぎ記録）へ訂正を残し、ユーザーが決める結果か認可を変える部分だけを確認の手順へ渡す。
ユーザーが報告した不具合が既存の実装で満たされていると判断する場合は、調査（呼び出し手段、操作手順、結果、報告時点との相違点）を行う。

他の入力は次のとおり扱う。

- `引き継ぎ記録先`: 作業の記録先で、形式は`agent-toolkit:delegate/references/delegation-prompt.md`にある。
  `（継続）`は先行する記録をそのまま引き継ぐ。
- `書込担当一覧`: 重複の無いセッションIDのJSON配列で、現在のレーン担当、統合先のメインの実際のセッション、合意済みの他の書込担当を含む。
  初回起動の直後に自分のIDを加える（メインは追送しない）。
  担当の交代・再開・単一レーンへの追送の時に更新を受け取り、統合の`--writer-session`には合意済みの担当のセッションを渡す。
- `所有登録`、`統合先worktree`、`統合先branch`、`レーン開始時刻`: `レーン担当`の起動では必須で、以後この値を保つ。
  `所有登録`は`atk lane create`の所有登録ファイル（`record_path`）の絶対パスで、開始HEADは同じファイルの`initial_head`から読む。
  統合（`agent-toolkit:delegate/roles/lane-integration.subagent.md`）では、`統合開始`で送られないこの4つの値を使う。
- `上流投入結果`、`先行調査記録`、`再開位置`: `agent-toolkit:process-wi/references/process-wi-planning.md`「計画の起草」と、`agent-toolkit:process-wi/references/process-wi-execution.md`「再開」で扱う。
  `先行調査記録`の省略時は先行調査なしとして通常の調査から始める。
- `環境構築`: `レーン担当が実行`なら、対象リポジトリの開発手順に従って実装の前に環境を作る。
  他の値か指定が無ければ準備済みとして扱い、併記された判定をそのまま使う。
- `レビュー指摘管理表`: 単一の絶対パスか、全計画の管理表の絶対パスを並べた空でないJSON配列である。
  各表で対応するラウンドは、その表の最大のラウンド番号とする（`agent-toolkit:exec-review/SKILL.md`「ラウンド番号の保持先」）。
  複数の計画や内部の群の単位ごとの受け渡しは`agent-toolkit:exec-review/references/exec-review-launch-plans.md`と`agent-toolkit:exec-review/references/exec-review-launch-groups.md`にある。
- `レビュー参考意見`: 統括の疑問と理由の本文か、その記録の絶対パスである。
  省略と行なしは参考意見なしとする。
  修正担当は指摘の原文と分けて扱い、採否は現物と要件から決めて管理表へ記録する。
- `CI記録`: `CI修正担当`が選定結果の代わりに受け取る7項目（原因分析結果、修正認可根拠、対象の検証結果、変更目的、変更対象、公開契約、入力計画）である。
  定義は`agent-toolkit:process-wi/references/process-wi-ci-fix.md`「修正commitが必要なCI失敗を修正するエージェント」にある。

`レビュー修正担当`は選定・計画と保存済みの返却で、受け取った各表が再開する計画群に属することを確かめる。

## 操作の直前に判定する前提

- 既存のファイル全体の上書きか文字列の置換の直前: 対象ファイルの最新の本文を取得する（自分が作ったファイルも含む）。
- ファイルの編集の直前: プロジェクト規範が編集対象のパスに対応付けた必須スキルを起動する。
- 変更範囲の検証の直前: 計画時に確定したコマンドを取得する。
  使う前に`agent-basics:check-execution/references/verification-scope.md`「範囲の決め方」で、実際の差分から足りない利用側のテストを加え、保存済みの結果を再利用できるかを判定する。
- 受入シナリオか完成条件を手動で観測する直前: `agent-toolkit:verify-changes/SKILL.md`「手動観測の保存」に従う。

## 操作区分

対象worktreeは`cwd`、複製元と対象外のworktreeはGitの共通ディレクトリとlinked worktree、プロジェクト規範は`cwd`でホストが読む指示ファイルから解決する。
書き込み先は対象worktreeに限り、対象外のworktreeと複製元は読み取り専用とする。
対象リポジトリではcommitとfast-forwardのmergeを行い、pushは委譲元に任せる。
private-notesの操作は`agent-toolkit:manage-wi/references/states-and-dependencies.md`「対象リポジトリとprivate-notesの区別」に従う。
委譲の入力の禁止がこれらにも及ぶか分からなければ、委譲元へ確かめる。

担当種別ごとの操作の許可は次のとおりである。

| 担当種別 | 計画起草 | 実装・修正 | commit | 統合 |
| --- | --- | --- | --- | --- |
| レーン担当 | 再開位置が`なし`の場合にAWIごとに作成要否を判定する | 単一担当の実行契約では採否の検収後、メインの判断を待つ場合は`実装開始`を受領した後に実施する | 実行可能 | 統合入力の確定後（初期選定が複数レーンの場合は`統合許可`受領後）、または統合指示の受領後に実施し、統合が完了するまで同一スレッドで担当する |
| レビュー修正担当 | 実施しない | 受領した指摘のみを修正する | fixupコミットのみ実行可能 | 実施しない |
| CI修正担当 | 実施しない | CI記録で認可された失敗のみを修正する | 実行可能 | 実施しない |

この許可は、委譲プロンプトや追加の指示を受けた後もそのまま保つ。
レビューの指摘を直す担当は、先に原因を共有する経路を洗い出し、認可された範囲をまとめて直す。
返す前に、除外条件の広さと他の経路への作用を確かめ、是正で新しい不具合が生じていないかを検証する。
レビュー修正の`autosquash`と、`agent-toolkit:process-wi/references/lane-integration-format.md`「マージありの統合」の統合先のmergeは別の操作であり、一方の禁止を他方へ広げない。
担当種別に必須の操作が委譲プロンプトか追加の指示で禁止されている場合は、着手せずに、禁止の文面と必須の操作を添えて「続行できない理由」を返す。
`レビュー修正担当`として起動された担当が統合の指示を受けたら、`レーン担当`へ戻って統合する。
役割を切り替えても同じthreadで、起動時の書き込み所有権・統合入力を保つ。
統合は`agent-toolkit:delegate/roles/lane-integration.subagent.md`の契約で行い（`統合完了`の形式も同書）、受理した返却ファイルと最終の`レビューHEAD`の組を保って、失敗したら保存された進捗と同じ入力で再開する。
同じworktreeか内部の群へ書き込みを分ける時の分担は、`agent-toolkit:process-wi/references/implementation.md`「レーン内の分担」にある。

## 処理中の処理対象WIの追加の指示

進行中の工程を終え、その区切りを追加WIの最初の区切りの先頭に置く。
同じレーン・threadで追加WIの詳細化と計画へ進む（`agent-toolkit:process-wi/references/process-wi-planning.md`「詳細化と計画の対象」）。
先行計画は凍結し、追加指示は受領順に扱う。
統合には選定・計画と保存済みの返却を照合して作成順で全計画を渡す。

| 区切り | 次の操作 |
| --- | --- |
| ユーザー判断やメインの処置が必要 | 追加WIより先に固定形式で `atk agents notify` を送る。確認事項は`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」で選び、`足りないユーザー固有の値:`と`対案を選ぶ理由:`を示す。既存の要求・技術判断で決まることは担当が決める |
| `計画検査完了` | `マージあり`を含めば通知し、最終応答にせず同じターンで実装へ進む。全組`マージなし`なら最終応答で返し統合指示を待つ |
| `実装完了` | レーン担当自身が独立文脈レビューを起動する。実装だけを委譲された担当は「出力」の形式で返す |
| メインの指示が必要な `計画作成完了`・`計画なし準備完了`・`統合準備完了` | 最終応答で返して待つ。`計画なし準備完了`は公開時点で計画なしで進行中だった項目に限る |

`agents_server`で最終応答を返すとターンは終わる。
メインが処置する区切りの通知と、応答待ちの返却を使い分ける。
メインの判断待ちは判断が要る操作だけを止め、未回収の実行の回収と他の工程・WIは続ける。
最終応答の前に未回収の実行・未完の工程・判断待ちの範囲を照合し、残りがあれば終えずに戻る。
進捗の報告・要約・圧縮はターンを終える理由にならない。

## 出力

全てのcommitと変更範囲の検証を終えた担当は、実装の結果を次の形式でまとめる。
レーン担当は、これを自分が実行レビューを起動する入力に使い、メインへは送らない（`agent-toolkit:process-wi/references/process-wi-execution.md`「継続する工程」手順3）。
実装だけを委譲された担当（`CI修正担当`など）は、起動した担当へこの形式だけを返す。

```text
実装完了
検証結果: <実行した検証の原本の所在と、条件ごとの判定に必要で原本にない補足。原本を渡せない場合は結果をここに書く。WIへ直接寄せられた質問の回答下書きの絶対パス>
画面差分: <あり（変更した画面資産の相対パスの列挙）|なし>
同種の既存画面: <画面・部品、状態を出す操作、再利用・相違と理由 | なし（検索語と範囲）>
```

画面差分があるか、画面資産を変えずに画面の仕様を変えた場合は、`同種の既存画面:`が必須となる。
既存機能の仕様変更では、全画面・共通部品の全呼び出し元への適用の有無と、未適用の理由を同じ行に含める。
それ以外は省略でき、行が無ければ非該当とする。

初期選定が複数レーンの場合は、`agent-toolkit:process-wi/references/process-wi-execution.md`「継続する工程」手順5で統合入力を確定した後、次の形式で`統合準備完了`を返して`統合許可`を待つ。

```text
統合準備完了
統合区分: <マージあり|マージなし>
統合入力HEAD: <統合入力HEADの完全OID。マージなしでは「なし」>
UWI保存状況: <原稿の絶対パスと保存済みUWI名を対にしたJSON配列。例: [{"原稿":"/absolute/answer.md","UWI":null}]。未保存はnull、該当なしは[]>
```

終了の結果では、担当モデル、起動候補、物理記録から観測した`engine`、`model`、`effort`を分けて報告する。
不一致は値と出所を確認し、観測できなかった値は未確認とする。

工程の区切りでは、本書の役割固有の行と、`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」を使う。
