# 選定済みの処理にWIを加える

処理対象と担当を記した選定YAMLへ追加・再開・移管を保存し、割当先へ届ける手順を示す。

## 処理対象WIの追加

追加の保存前に、選定原本を作成時・統合時と同じ定義で検査する。
複数の不備が返ったら、診断が示した欄をまとめて直してから、同じ追加操作を再実行する。

AWIの保存後は、選定の更新・意味検収、状態の変更と追送まで進める。

長い先頭項目と並行して処理する分は、初期選定の下限まで先頭から選ぶ。
開始後の追加は次の手順で判断し、着手済みの項目の完遂は保つ。

1. 処理中に見つけた不良は先に`agent-toolkit:process-wi/references/process-wi-lanes.md`「処理中に見つけた不良の扱い」に従い、追加の承認前にdelegateの「受領後の扱い」に従う。
   明示された追加と、`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」で選んだ候補に本節の操作を使う。
   `agent-toolkit:process-wi/references/process-wi-selection.md`「明示された目標からの実行」で必要と確定した作業も対象にする。
2. ユーザーが実行中にキュー操作（UWIへの回答、AWIの投入）を伝えたら、可否を問い直さずに同じ実行への追加指示として扱う。
   追加を明示した項目と伝えられた項目を候補差分とし、UWIは投入元のセッションを問わない。
   UWIの指定がなければ、次のコマンドで処理対象外の回答済みかつ未終了のUWIを全て取得する。

   ```text
   atk wi show --all --type=uwi --answered=yes --status=processable --target-repo=<対象リポジトリの絶対パス> --target-branch=auto --pull
   ```

   取得した本文は`agent-toolkit:process-wi/references/process-wi-selection.md`「処理対象の決定」の回答済みUWIと元項目の扱いで分類する。
3. 同じ実行へ加えるために起草・投入したAWIは、投入を他の担当へ委譲した場合も、保存後の正式なファイル名を受け取った直後に候補差分へ含める。
   ユーザーが伝えた個別のUWIとAWIは`atk wi show <WIファイル名> --target-repo=<対象リポジトリの絶対パス> --target-branch=auto --pull`で取得する。
   強制同期の後も未回答、項目の不在、更新前の内容のいずれかなら、draft-wiの投入と取得にある再取得の条件を適用する。
   回答を確かめたUWIは、`agent-toolkit:manage-wi/references/answer-transitions.md`「回答後の状態遷移」へ渡す。
   ユーザーが名指したWIは、追加の指示と対象が確定した直後に候補差分へ含める。
   いずれも他の要求の起草・検収・保存の完了を待たずに手順4か5へ進む。
   手動の単回実行では、目標から具体化した必要作業を除き、伝えられていない新規項目と振り返りAWIをキューに残す。
   常駐では`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」で判定する。
   `ready`一覧は初期選定のまま保ち、新着の確認には処理可能WIの一覧を使う。
   この発話の解釈の規則はこの節が定め、他の文書はこの節を参照する。
4. 初期選定中に受け取った場合は、開始時の候補との集合和（同じ名前は1回）を同じ出力先へ保存し、選定、競合の確認、未遷移分だけの処理開始、最新の保存後チェックをやり直す。
   初回の集合の情報も合流先で保つ。
5. 選定完了後の候補差分は、`agent-toolkit:process-wi/references/process-wi-selection.md`「処理対象の決定」と同じ一覧取得・候補判定で作る。
   現在の候補は初回のコマンドから`--snapshot-output`だけを外し、次のコマンドで同期・取得する。

   ```text
   atk wi list --jsonl --state=processable --selection-candidates --target-repo=<対象worktree> --target-branch=auto --pull
   ```

   標準出力だけを候補JSONLの原本として保存し、手順6の`--candidate-file`へ加工せずに渡す。
   警告は標準エラーで別に確認する。
   警告を混ぜたファイルが拒否された時は、元の選定を変えずJSONL原本を指定し直す。
   既存項目の変化も調べるために`--new-since`も使わない。
   正規化した対象リポジトリとWIファイル名の組で現在の担当・選定記録と比べ、担当中の項目は重複させない。
   未完のままinboxへ戻った選定済み項目は「既存WIの再開」へ渡し、新規の割り当てには入れない。
   未選定で依存を解消した項目と、同じ選定の先行項目だけを待つ項目は候補差分に含める。
   外部の依存先などを待つ項目は割り当てない。
   追加分のWIと割当を意味判断YAMLへ書く。
   次に、初期選定と同じ基準を適用する。
   基準は`agent-toolkit:process-wi/references/process-wi-selection.md`「処理対象の決定」にある。
   `agent-toolkit:process-wi/references/process-wi-selection-allocation.md`「調査とレーン分け」も基準とする。
   分類、再開位置、処理開始、集合の一致を確定し、担当と作業資源は次の2段で決める。
   1. 担当（レーン担当、メインの直接作業、別のサブエージェント）と資源（既存レーンへの合流、専用worktreeを要しない作業）の組を、品質・費用・時間の順に比べる。
      列挙外の手段も同じ比較に含め、認可・書き込み所有権と同じ再開計画の不可分性を守る。
   2. 選んだ組へ、選定YAMLへの記録、レーン数の上限、統合とWI終了の手順を当てはめ、成立しない組は上限の内側で組み替えるか別の組へ切り替える。
      メインがレーンを引き取る場合は`agent-toolkit:process-wi/references/process-wi-additions.md`「同一主題の追加指示」手順1、別の担当への書き込み所有権の移し替えはdelegateの作業ツリーの保護に従う。

   上限は見込みで変えない。
   追加時点の対象系統の候補原本からCLIが算定する。
   担当を選ぶ理由と、レーン数が上限に収まるかの判定は別に扱う。
   同じWIの既存割当を重ねず、統合済みの割当を現在の上限の使用数から除く。
   既存レーンのAWIと追加候補は、`再開位置`の計画識別情報を比べる。
   同じ再開計画は別のレーンで進めると統合の衝突や手戻りが生じるため、その費用を比較に含め、既存レーンへの合流を基本とする。
   追加分は最終レーン名を直接指定する。
   既存の割当へ合流する追加はその識別子を、新設は`lane-<先頭WIのID>`を最終レーン名とし、回収で空いた番号を名前に使って旧割当へ合流させない（「対象と保存先」の手順3は`agent-toolkit:process-wi/references/process-wi-selection.md`にある）。
   通常の追加でも、空いた担当への追加と新設で、読込・検証の共有、書き込み・依存と最長経路を比較する。
   常駐では認可・依存・保留・系統の条件を満たす候補のうち、比較で既存レーンが選ばれるものを先に加える。
   上限に達していても既存レーンへの合流は止めない。
   新設が必要で追加時点のCLIの算定上限に空きがなければinboxに残し、次の取り込み契機で判定し直す。
   新設が妥当なら同じ追加操作で指定し、追加後の上限と再開計画の不可分性を検査する。

   追加処理の前に、検収済みレーンの統合状態が`agent-toolkit:process-wi/references/process-wi-lane-integration.md`「統合とAWI終了」の公開操作で保存されていることを確かめる。
   統合後に要求・完成条件が変わった既存WIは、「既存WIの再開」の`--reopen-wi`へ`--new-plan`を加え、対象だけの再開位置を`なし`へ戻して元レーンの新計画で扱う。
   再開対象外のWIの状態と保存済みの配分履歴は保つ。
   観測だけが残った再開には`--new-plan`を付けず、凍結した計画を使う。
6. 追加分の意味判断YAMLを次の操作の標準入力へ渡す。
   未着手の通常AWIは `inbox` のまま追加する。
   再試行・移管で再割当する前には、同期済みキューと同じ実行の選定YAMLに記録された担当を照合し、現在の割当を重複させない。
   手順5で使った候補原本と既存割当を読み、候補数、上限、依存の順序を確かめる。
   明示WIだけを対象とする起動は`--wi <WI名>`を反復して渡す。

   ```text
   atk run-script pick-wi-check -- <既存選定YAML> --merge - --candidate-file <追加の候補JSONL> --output <元の選定結果の出力先ファイル> --work-dir <対象リポジトリの絶対パス>
   ```

   旧形式を引き継いで追加する場合だけ、`agent-toolkit:process-wi/references/process-wi-selection-fields.md`「選定の生成入力」の旧形式を使う。

   割当不足を追加前に点検する時は`agent-toolkit:process-loop/references/orchestrator-recovery.md`「着手可能な未割当の照合」を使う。

7. この統合操作は、全体チェックが成功した時だけ元の選定YAMLを更新し、項目の書き換えはこの操作を通じて行う。
   終了コードが0以外なら分類か割り当てを直して再実行し、保存の成功、意味検収、集合と依存順の検収を終えた追加分だけをレーン担当へ渡す。
   保存先、追加したWIと追加後のN・上限Bは成功時の出力で確かめる。
   保存後は`agent-toolkit:process-wi/references/process-wi-additions.md`「処理中に確定した必須是正レーン」手順5の送信時機に従って元担当へ追送する。
   新設したレーンは先行条件に従って既存のレーン資源の手順で起動する。
   必須是正は`agent-toolkit:process-wi/references/process-wi-additions.md`「処理中に確定した必須是正レーン」で検収まで続ける。
8. 確定した集合と準備済みの作業ツリーは、通常レーンの数にかかわらず`agent-toolkit:process-wi/references/process-wi-execution.md`の単一担当の実行契約へ渡す。
   追加WIは手順5で選んだ担当と資源へ渡し、初期選定で確定した工程調整の担当体制を保つ。
   通常のレーン担当以外が行う場合も、選定の所属レーンと、`agent-toolkit:process-wi/references/process-wi-lane-resources.md`「書き込み所有権とレーンの境界」、実行レビュー、統合とWI終了の契約に従う。

### 既存WIの再開

同じ選定YAMLに記録されたWIの残工程を再開する場合は、新規のWIの追加と区別し、初回の所属レーンを保って次の公開操作で再開対象だけを未統合へ戻す。

```text
atk run-script pick-wi-check -- <選定YAMLの絶対パス> --reopen-wi <既存WI名> --output <同じ選定YAMLの絶対パス> --work-dir <対象リポジトリ>
```

複数の再開対象は`--reopen-wi`を繰り返す。
初回と各追加時点の配分記録、同じレーンの他の統合済みWI、他のレーンの履歴は保たれる。
全体検査と保存の成功後、保った元レーンの担当と資源へ残工程を渡す。
追加候補と再開対象は`agent-toolkit:process-wi/references/progress-evidence.md`「処理の妨げを解消するWI」で先行の要否を選び、元レーンの担当へ着手順を伝える。
新しいレーン名の追加、初回の割当の書き換え、選定の原本の退避で代用することは避ける。

### 未着手WIの移管

初回の割当か追加かによらず、まだ着手していないWIは、負荷の偏りを直すため、次の公開操作で既存の別レーンへ移せる。

```text
atk run-script pick-wi-check -- <選定YAMLの絶対パス> --transfer-wi <WI名> --to-lane <移管先の既存レーン> --output <同じ選定YAMLの絶対パス> --work-dir <対象リポジトリ>
```

統合済みのWI、凍結した再開計画を持つWI、移管元のレーンが統合途中で処置対象にしたWIは移せないため、元のレーンで扱う。
`初回配分`は初回の配分を確かめる根拠として保たれ、移管後の依存順・上限は現在の割当で検査される。
旧形式の時間欄を持つ選定の移管だけは、`--lane-cost-updates`で移管元と移管先の配分を更新する（`agent-toolkit:process-wi/references/process-wi-selection-fields.md`「旧形式の所要と配分」）。
統合済みのレーンへ移すと移管先のレーン行は未統合へ戻る。
移管元は移したWIの`移管元レーン`へ残し、初回と追加時の配分記録は書き換えない。
保存済みの配分の上限、同じ再開計画の不可分性、依存順のいずれにも違反が無い場合だけ保存される。
再mergeでは同じWIの二重の追加が拒否されるため、移管の代わりに再mergeを使うことは避ける。
保存の後は`agent-toolkit:process-wi/references/process-wi-additions.md`「処理中に確定した必須是正レーン」手順8に従って担当と資源を組み直す。
