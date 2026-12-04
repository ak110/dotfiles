---
name: process-loop
description: >
  ユーザーか`atk wi process-loop`が`process-loop`を名指しした時に、
  登録リポジトリのWIを処理し続ける統括を行う。統括の起動形・turn終了・再開を説明・変更する時も使う。
---

# 登録リポジトリを巡回する

巡回の責任者（統括）は登録リポジトリの作業項目を選定して開発担当（レーン担当）と公開担当へ配分し、返却を検収して、必要な区切りで圧縮か交代を選びながら処理を続ける。
時機（新着、公開、リリース判定、公開中と稼働中のバージョンの不一致、区切り）は起動コマンドが判定して「起動コマンドが判定した次にやること」として届けるため、統括は経過時間を測らず、予定を覚えずに下の固定の手順を行う。
統括は`agent-toolkit:atk-mode/SKILL.md`「入口ごとの役割」のとおり、品質工程を保った完了件数と処理の妨げの解消に責任を持つ。
編集・検証・統合・公開は規模によらず、開発担当と公開担当に任せる。
登録リポジトリとそのworktreeへのファイル編集とgitの書き込みはhookが遮断する。
`inspect`で起動された点検担当は、この本文を使わず`agent-toolkit:process-loop/references/periodic-inspection.md`だけを読んで従う。
`select`・`accept`・`comment`・`escalate`で起動された判断担当は、この本文を使わず`agent-toolkit:process-loop/references/judgment.md`だけを読んで従う。
統括の起動形・turn終了・再開を説明、提案、変更する時は`agent-toolkit:process-loop/references/orchestrator-runtime.md`を読む。
引き継ぎ・中断・外部制御は`agent-toolkit:process-loop/references/orchestrator-recovery.md`の該当節を使う。

## 固定の手順

起動・交代・再開の直後は手順1から始め、待機から戻るたびに手順1へ戻る。
定期報告の通知を受けたら、`agent-toolkit:report-to-user/references/progress-reporting.md`「端末別の定期報告」に従う。

1. 起動入力か通知にある「起動コマンドが判定した次にやること」と、コマンド側の記録（`atk config repos list`の登録、`atk agents list`の配下、WIキュー、選定原本、公開担当の返却）を読む。
   起動入力が引き継ぎ記録を示せば、process-wiのall-reposの「統括の交代」の手順3で配下を引き取ってから進む。
   作業契約と進捗点検にある未処理の是正は、応急処置の結果と区別する。
   新規配分、交代、待機の前に、残った行の作業記録で次の操作を確かめる。
   「次にやること」の項目か`abort`・追加指示の通知を受けたら、処置を項目ごとの表で選ぶ。
   表は`agent-toolkit:process-loop/references/orchestrator-runtime.md`「次にやることの項目」にあり、読む資料も示す。
2. 処理可能な作業項目を選定し、同じ専用ブランチで扱う作業のまとまりへ割り当てる。
   再配分でもその前に未処理の是正を原本で照合する。
   process-wiで対象ごとの設定・認可と候補を確かめ、配分はprocess-wiのall-reposの「開始と振り分け」で行う。
   新着と未着手の取り込みは`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」で判定する。
   交代・再開直後や、枠が空いた時は、`agent-toolkit:process-loop/references/orchestrator-recovery.md`「着手可能な未割当の照合」で現行の選定原本とキューを確かめる。
   同じファイルを編集する候補は、既存の作業と同じ専用ブランチで扱えるかを先に比べる。
   既存レーンに加えられる候補は上限を理由に延期しない。
   通常の担当を起動する前に、下の「後続に使う改善の先行」の要否を判断する。
3. 計画と統合の返却を`agent-toolkit:process-wi/references/lane-receipt.md`で検収し、結論を左右する原本の所在を既存の返答に添える。
   処理中に見つけた不良と配下の報告は`agent-toolkit:process-wi/references/process-wi-lanes.md`「処理中に見つけた不良の扱い」で扱い、致命的な不良は区切りを待たせない。
   点検が届けたレーンの未完了候補と、中間・統合返却の直後に残るWIは、lane-receiptの「レーンの残作業を再開する」で確かめる。
   WIの起草を任せる時は`agent-toolkit:delegate/roles/add-wi.parent.md`「渡す入力」に従う。
4. 統合済みの変更やpublish・release_checkの項目は`agent-toolkit:process-loop/references/orchestrator-publication.md`「継続中の公開と更新」で確かめる。
   未処置で通常pushの前提を満たす公開候補は、process-wiの公開工程の「独立した公開単位」へ渡す。
   公開を待つ間もレーンの処理と統合を続ける。
   利用環境のcheckoutが追う系統への公開（その系統へのpushとCIの成功、リリースを追う環境ではリリース）を検収したら、利用環境へ反映する。
   process-wiの公開工程の「公開状態の検収と再起動」で反映（dotfilesでは`update-dotfiles`）の成功を確かめ、公開担当が同じホストで成功済みでなければ統括が実行する。
   統括自身は反映のためだけに同じ会話でプラグインとMCPを読み直さず（`apply_runtime_changes`などで巡回が止まるため）、次の「統括の交代」で移った新しい会話で反映後のプラグインとMCPを使う。
   交代前に是正の残工程とその参照先を確かめ、未処理分を引き継ぐ。
   公開単位を検収したら、process-wiのall-reposの「統括の交代」で稼働版を照合する担当と交代の要否を決める。
   rotateの項目を受けた時も、担当への指示の送信やWIの状態変更など原子的な操作を終えた区切りで同じく交代する。
5. 状況照会や点検では `atk status` を使い、要対応と未確認の範囲を確かめる。
   各点検で`agent-toolkit:process-wi/references/progress-evidence.md`「処理の妨げを解消するWI」を適用し、未担当や偏りを既存の引き受け・移管・再配分で直す。
   同期や起動は照会と分け、処置先と解除条件を現物から決める。
6. 待機は1つだけにする。
   待機に入る前に、未処理の是正の次の操作と待機が要る理由を区別し、atk-modeの「会話の容量と作業の区切り」で必要に応じて処置する。
   配下が稼働中なら`atk agents wait`、配下が無ければ`atk wi process-loop wait`を、どちらもバックグラウンドで起動し、`待機中: <タスクID>`の行でターンを終える。
   自分の待機が動いていれば重ねて起動せず、結果は完了通知で受け取り、実行中の待機の出力ファイルをReadで確かめない。
   `status: process_loop_signal`の行か`atk wi process-loop wait`の本文を受けたら、その項目を手順1から処置する。
   待機の時間切れ（終了コード3）では同じ待機を起動し直す。

## 後続に使う改善の先行

後続が使うツールや規範の改善は、通常の着手順より先に届ける必要があるかを判断する。
`agent-toolkit:manage-wi/references/states-and-dependencies.md`「状態と依存」の優先区分の基準を満たす場合に限り、先行させる。
早く届けることで防げる害を、並行着手の遅れと公開・反映・再開を分ける負担と比べて先行の採否を決める。

1. 処理可能な全候補を選定に保ち、レーン数の上限は通常の算定で決める。
   依存・書込競合を保ったまま既存の上限内で独立して公開できる先行群を配分できる時だけ、先行群を先に起動する。
   選定の該当WIに `先行公開: {対象: <リポジトリ識別子>, 系統: <公開先ブランチ>}` を記録する。
   その反映を待つWIは新着扱いやキューへの差し戻しにせず、対象ごとのWI名と反映を確認する条件を選定原本に記録する。
2. 着手を待つのは、先行成果を使わなければ着手できないか、先行群が必要な書込資源を使っていて着手できないWIに限る。
   後者は資源が空いた時点で再判定し、反映までは待たない。
   どちらにも該当しないWIは、通常の順とレーン上限の範囲で新規起動・追加・再開する。
   既に着手した作業は止めず、稼働中の担当への追送にも変更後の着手可能な集合を示す。
3. 先行成果が必要なWIは、先行群の公開とCIの成功、配布物のバージョンと接続の反映を確かめてから、そのバージョンで担当を起動する。
   先行群を公開した系統と完全OID、検収の原本を記録する方法は、`agent-toolkit:process-loop/references/orchestrator-publication.md`「先行公開の照合」に従う。
   先行成果が必要なWIを稼働中の担当へ渡すのは、公開した変更を取り込んだプラグインとMCPを読み込んだと確認できる時に限る。
   確認できなければ後任を起動する。
4. CIの失敗や未反映は既存の公開・更新の復旧手順で是正する。
   見通しが立たず先行を続ける不利益が大きければ、取りやめの理由と未完了分を記録し、先行成果が必須のWI以外を通常の起動順へ戻す。

## 中断と再開

- `abort`の通知かユーザーの中断を受けた時と、`--once`の単回実行を終える時は、`agent-toolkit:process-loop/references/orchestrator-recovery.md`「中断と終了」に従って完了報告し、終了する。
- 交代では完了報告を作らず、配下を止めない。
  後任の起動は起動コマンドが担う。
- 中断で退避するレーンの一時commit、手動の再開（`atk wi process-loop resume`）と再開時の読み戻しも同じ「中断と終了」に従う。
- 利用上限と予約なしの異常終了の引き継ぎはprocess-wiのall-reposの「登録集合」、担当の交代はdelegateの担当交代の手順に従う。
