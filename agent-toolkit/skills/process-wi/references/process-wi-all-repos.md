# 登録全体のAWI処理

統括が対象・系統ごとに候補、作業ツリー、担当を確定し、受け取った成果を検収して公開へ渡す。
手動の`process-wi all-repos`では登録対象を1回処理して報告する。
常駐で随時選定と公開を並行する条件はprocess-loopが定める。

## 開始と振り分け

1. 統括は「登録集合」から対象と系統を確定する。
   同じ会話の再開では、取得済みの対象一覧・候補・所有を再利用する。
   初回は各対象の登録元を直接編集せず、「worktreeと資源」で残存登録と稼働中のwriterを調べる。
   同じ対象と系統を使用中なら保留し、空いている対象は固有手順か既存のWorktreeCreateで系統の先端から専用作業ツリーを準備する。
2. この起動または再開へ引き継いだ未検収のupdate-dotfiles実行がある場合だけ、`agent-toolkit:process-wi/references/process-wi-selection.md`「直前の同期結果の検分」の更新ログの確認を、選定と担当の起動と並行して始める。
   対象が複数でも同じ更新の実行の確認は1つにまとめる。
3. 取り込み契機ごとに、統括が全対象で共通の `atk wi pull` を1回行う。
   その後、対象ごとの一覧では `--pull` の代わりに `--skip-pull` を指定し、同じ取得結果を使う。
   起動直後の初回は対象の作業ツリーで`agent-toolkit:process-wi/references/process-wi-selection.md`「処理対象の決定」の初回取得を`--jsonl`で行う。
   候補の出力と開始時集合は、それぞれ`candidate_file`と`snapshot_file`へ保存する。
   開始条件の診断と対象ごとの候補・作業ツリーを `repositories` の順序付きJSON配列へ記録する。
   各対象の書き込み担当を重ねず、選定から検収まで同じ作業ツリーを使う。
   `lane_session_id`は対象・系統ごとに別の識別子を初回に割り当て、既存の所有から再開する時はその値を保ち、レーン操作の`--session-id`へ明示する。
4. 対象worktreeの作業に入る前に、その対象の`AGENTS.md`、`CLAUDE.md`、作業に関わるプロジェクトスキルの実在する`SKILL.md`を絶対パスで読んで適用する。
   ホームなどプロジェクト外のcwdでは、対象のプロジェクトスキルを明示的に読み込み、通常のプロジェクトhookが担う確認を自分で行う。
   WorktreeCreateとWorktreeRemoveは、対象の設定を読む既存の`atk`操作で実行する。
5. 統括は全対象の配分、選定結果と成果の検収、公開・CI・報告を所有し、対象数にかかわらず各対象・系統のレーン（`exec`）と公開担当を直接起動・管理する。
   統括は`agent-toolkit:atk-mode/SKILL.md`「入口ごとの役割」の責任と境界を守る。
   製品の編集・検証・統合・公開は規模によらずレーン担当と公開担当に任せる。
6. 各対象は、process-wiの「実行順」に従い、対象ごとの専用レーンで処理し、取り込み時のCLIの上限で増減する。
   取得した候補・readiness・対象worktree・対象別の`lane_session_id`を使う。
   計画・実行レビューは対象worktreeごとに分け、開始時のCI点検、監査、UWIも対象ごとに行う。
   公開・CI・リリース・延期adoptは統括の別の流れで、対象ごとに公開担当を起動して行う。
7. 開始後は、点検担当の通知、new_workの項目、公開単位の検収のたびにレーンの過不足を見直す。
   `agent-toolkit:process-wi/references/progress-evidence.md`「処理の妨げを解消するWI」の担当と偏りを確認し、既存の配分と統合・公開へ判断を渡す。
   追加の対象は`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」で決め、手動の単回実行では同節の単回の扱い（ユーザーの明示と目標に必要な作業だけを加える）に従う。
   初回・追加・再開とも、process-loopの「後続に使う改善の先行」は、同節のとおり依存するWIか書込資源が空いていないWIに限って着手を待つ。
   独立して進められるWIの起動・追送は続ける。
   対象ごとの処理可能な件数と稼働レーン数を `atk status` で比べ、追加配分の候補を得る。
   未確認の割当・書込範囲は選定原本と照合する。
   `agent-toolkit:process-wi/references/progress-evidence.md`の点検の証拠で候補を確かめ、空き枠への新規レーン起動と、稼働中のレーンへの未着手・引き継ぎWIの重複しない配送（delegateの「停滞の検知と巻き取り」）に使う。
   既存選定で担当が決まっているWIは、`inbox` でも新規起動・追加へ重ねて渡さない。
   `processing` の項目は保存済みの再開位置から続ける。
   `atk agents list`にいないだけでは終了とは判断せず、開始時の集合と有効な選定・所有を保ち、レーン上限は追加時点の算定を使う。

## 取得済み候補の受領

`repositories`は対象別のオブジェクトの配列である。

- 各要素は`target_repo`、登録元の`registered_worktree`、準備済みの`worktree`、`common_dir`を持つ。
- 識別子`target`も常に持ち、系統を登録したリポジトリでは`<target_repo>@<系統>`、それ以外では`target_repo`と同じ値である。
  系統を登録したリポジトリの対象は、処理する系統`target_branch`と、系統を省略したWIの宛先の系統`default_branch`も持ち、process-wiの「系統を登録したリポジトリ」に従って処理する。
- 候補と選定の項目は`candidate_file`、`snapshot_file`、`readiness`、`lane_limit`である。
- 対象別のレーン操作の識別子は`lane_session_id`に置く。

1. 開始時の候補には統括が取得した`candidate_file`を使う。
   `pick-wi-check --generate --candidate-file <candidate_fileの絶対パス>`に同じ対象worktreeを指定する。
   足りない本文と依存先だけを通常のキューのCLIで補う。
2. 新規と既存の区別には取得した`snapshot_file`（初回の取得と同じ全状態・全種別の識別子の集合）を使い、本文を持つ候補一覧とは別に持つ。
   手動の単回実行は再開の後も初回の集合を引き継ぎ、欠落か破損があれば原本を回復する。
   常駐では新着の検知を起動コマンドが区間ごとの集合で行ってnew_workの項目で届けるため、統括は集合を交代へ引き継がず、各区間の初回の取得の集合を使う。
   候補は取り込み契機ごとに取得し、追加分を選定原本へ追記する。
   新着、既存WIの再開、内部依存待ちの追加は`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」で判定する。
   常駐では処理済みの対象も含める。
   既存レーンへ加えられる候補を先に扱い、新設にだけレーン数の空きを求める。
3. 回答済みのUWI、候補の分類、開始時のCI点検は`agent-toolkit:process-wi/references/process-wi-selection.md`を使う。
   選定YAMLとNは対象ごとに分け、レーン上限も対象別のNから求める（形式は`agent-toolkit:process-wi/references/process-wi-selection-format.md`）。
4. 候補が1件であることと、その候補に着手できることは別に確かめる。
   取得した候補・readiness・対象別の選定・`lane_session_id`の対応を保ち、直接起動したレーン担当の終了を統括の終了確認と回収で確かめる。

## 担当の役割

統括は受け取った全対象を判断・確認し、直接起動したレーンと公開担当の結果を検収して完了を報告する。
統括はレーン上限、共有の検証能力、各対象に固有の終了条件を守る。

1. 要求の中の追加ファイルの編集はレーン担当の判断に任せ、重なりを理由とする事前通知や選定記録の更新は省く。
   競合は`agent-toolkit:process-wi/references/lane-receipt.md`「統合の許可」に従う。
2. 統括は対象ごとに選定とレーン配分を確定し、各レーン担当（`exec`）へ実装・実行レビュー・統合を委譲して統合結果を受け取る。
   統括はレーン担当の返却が示す判断と根拠を`agent-toolkit:process-wi/references/lane-receipt.md`「実測と判断の検収」で検収する。
3. レーン担当が稼働中は所有を移さず、未割当の仕事だけを「開始と振り分け」の見直しへ渡す。
   終了済みのレーン担当の再開は、同じ対象・所有を確認し、既存の終了観測と所有の移譲を経てから行う。
4. 配下のレーン担当の確認事項・担当外の発見・改善点は統括へ届く。
   手動の単回実行では実行全体で1件にまとめる。
   配下の担当は祖先の対話CLIを終える`atk agents-exit-session`を呼ばず、返却と終了観測を統括へ渡す。
   統括は対象別の結果を確定し、常駐では随時取り込みと並行する公開へ戻る。
5. 統括は、自分が観測した不良・是正要求・改善点と、配下の担当からの報告へ`agent-toolkit:process-wi/references/process-wi-lanes.md`「処理中に見つけた不良の扱い」を適用する。
   - 受け取った時に処置の根拠と残る前提を検収し、独立した別要求はその時点から起草を進める（投入準備の前倒しは`agent-toolkit:process-wi/references/process-wi-publishing-execution.md`「公開担当の起動と並行工程」）。
   - 不良・改善候補の受領時、公開単位の検収時、点検通知の受領時に、直近3時間に控えたか起票した候補を、利用主体の損失とそれを起こした仕組みの組で束ねる（`agent-basics:bugfix`「バグの類型」）。
     3時間は個々の発生にだけ適用する。
     対策は `atk wi list --skip-pull --type=awi --state=all --summary-only --target-repo <対象>` で全状態・全期間を得る。
     起票元を限定せず、題名が違っても同じ害の対策になりうる候補を選び、`atk wi show <候補ファイル名> --skip-pull` の本文を比べる。
     `atk wi grep -F -e <検索語> --skip-pull --state=all --target-repo <対象>` は候補を補うために使い、語句が一致しないだけでは対策なしとしない。
     週次のメタ分析と同じく、重複起票を除く独立した発生が2件以上あり、対策のAWIも受理済みの起草依頼もないと確認してから起票する。
     照会できない束は未確認とし、確認できるまで起草を依頼しない。
     型の原因、個別修正で防げない害への対策、各WI名を書き、個々のWIは変えない。
     起草依頼が受理されたら、束と依頼の識別子か原本の所在を候補の控えに残し、保存後は対策の正式なWI名を追記する。
     受領・検収・点検通知では控えも照合し、正式名の到着を待つ間も同じ束を重ねて依頼しない。
   - 委譲先が不要・担当外とした事象も、統括が根拠と保つべき成果を確かめて処置を決める。
   - 保存したWIは正式名を受け取ってから、常駐では`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」へ渡し、選定への追加と担当への追送を確かめる。
     手動の単回実行では同節の単回の扱いに従い、ユーザーの明示か目標に必要な作業に当たらないWIはキューに残す。
   - 最小の直接修正の担当・基点は同節の手順4で決め、統合済みの対象の独立した修正をレーンへ繰り返し加えない。
   - 回避と正式対応AWIだけの報告では、残る工程か次のセッションで同じ停止が起きない根拠を確かめ、根拠が無ければ書き込みを担う配下の担当へ直接の修正を指示して検証結果を受け取る。
6. 配下の担当を待つ間の進捗点検では、delegateの「成果物側の観測」に従い、活動の有無と、工程の所要・反復の妥当性を分けて判断する。

## 登録集合

登録集合は、`atk config repos`の`repositories`のうち`process_loop`が有効な項目のローカルworktreeで決まる。
直接編集は`edit=allow`のリポジトリだけで行い、`awi`・`deny`・未登録は`agent-toolkit:process-wi/references/process-wi-lanes.md`「処理中に見つけた不良の扱い」手順4の扱いに従う。
検証OSの選定はprocess-wiの「検証環境」に従い、登録した`platforms`を各担当へ引き継ぐ。
登録の変更は次の取り込み契機の取得から反映され、処理中の集合は取得時点のまま保たれる。
開始の判定と更新は統括のセッションで行い、ランチャー（統括を起動する`atk wi process-loop`）は`resume`で登録された再開の予約を消費して起動する。

予約なしの異常終了で、完了を報告せずに終えた対象は完了扱いにならず、次の統括は残っているレーンの所有登録、準備済みworktree、WIキューの状態から引き継ぐ。
統括CLIの終了後は`atk agents list`と実プロセスで配下の生存を確かめ、未統合のレーンとdirtyなworktreeを保った状態でdelegateの「後任の起動と子の回収」に進む。
利用上限の時の同じ会話の再開と、予告を受けた統括が先に保存する内容は、report-to-userの「常駐から起動された統括の保存と再開」に従う。

## worktreeと資源

再開では既存の作業ツリーと未完了の成果を再利用する。
対象の準備前に、`agent-toolkit:process-wi/references/process-wi-lane-resources.md`「レーン資源の作成・再利用・回収」の手順1・2で、前回の残存資源を回収する。
配下のレーンは`agent-toolkit:process-wi/references/process-wi-lanes.md`の公開`atk`操作で作り、対象別の`lane_session_id`を保つ。
準備・統合・実行レビューは同書と`exec`の役割文書（委譲元向け）へつなぐ。
公開とCIの検収は`agent-toolkit:process-wi/references/process-wi-publishing-execution.md`へつなぐ。

## 統括の交代

常駐の統括は、起動コマンドからrotateの項目（前の区切りから3時間、統括の会話の稼働が20時間）を受けた時に、配下のレーンを稼働させたまま新しい会話へ交代する。
version_mismatchの項目か公開の検収で、稼働版の取り込みに新しい対話が要ると判定した時も交代する。
容量による交代と明示圧縮はatk-modeの「会話の容量と作業の区切り」で選ぶ。
統括は経過時間を自分で測らない。
公開単位の検収だけでは交代しない。
交代する場合は後任が手順4で稼働版を検収し、交代しない場合は現統括が同じ方法で稼働版を確かめる。
単回実行（`--once`）はprocess-loopの「中断と再開」の通常終了に従う。

対象は、`atk agents-exit-session` で終了できるClaudeの統括（OSを問わない）と、Linuxの対話端末で動くCodex・Antigravityの統括である。
それ以外では `unsupported` で統括は終了しない。
従来どおり配下writerへ保存して終えるよう引き継ぎ、終了を観測してからユーザーの操作か既存の手段で終了する。

1. 担当への指示の送信やWIの状態変更など、統括自身の原子的な操作が終わった区切りで交代する。
   全体作業契約・選定原本の絶対パスと、未完の約束、公開の途中段階、各レーン・公開担当の `session_id`、`lane_session_id`、worktree、受領待ちの工程を交代の引き継ぎ記録に置く。
   現在の要求・認可は「ユーザーの決定」として作業契約と原文を指す。
   原本から戻せない手段や運用上の結論は「エージェントの判断」として理由とともに引き継ぐ。
   後任が未保存の型の対策を重複して依頼しないよう、受理済みの起草依頼を含む候補の控えの所在を渡す。
   前区間の振り返りは交代の時点で起動コマンドが起動するため、引き継ぎ記録に入力を置かない。
2. Claude Codeでは、統括自身の結果監視専用のバックグラウンドタスクを起動時のタスクIDで特定できる場合に限り、`TaskStop`で止めてから交代へ進む。
   特定できないタスクや停止を拒否されたタスクは止めず、通常の完了通知を待つ。
   `atk wi process-loop rotate --handoff-file <記録の絶対パス>` の受理を確認してから `atk agents-exit-session` を実行する。
   交代の終了要求は、同じ会話のバックグラウンドタスクが無いというホストの判定が届くまで保留する。
   一覧が欠けた場合は空とみなさず、完了通知かホストの状態が確認できてから同じ終了操作をやり直す。
   交代用の完了報告は作らない。
   配下のwriterの終了を求めず、通常終了の所有解放と実行中・未統合のレーン資源の回収は行わない。
3. 後任は起動入力で渡された記録を読み、`agent-toolkit:work-contract/references/continuing-work.md`「圧縮と再開の後の復元」に従う。
   次の判断に使うユーザーの決定は、引き継ぎの帰属をそのまま使わず原文と照合する。
   型の対策の起草中の束と正式名待ちの状態は、候補の控え・全体作業契約・引き継ぎ記録から戻す。
   引き継ぎ・全体作業契約から対象・系統と選定原本の絶対パスを復元し、「開始と振り分け」の全対象共通の `atk wi pull` を行う。
   成功後、追加配分や待機に進む前に
   `agent-toolkit:process-loop/references/orchestrator-recovery.md`「着手可能な未割当の照合」を行う。
   引き継ぎにWI名が無いことは候補から外す理由にしない。
   MCPの `transfer_ownership` の `predecessor_session_id` に前任を指定して子を全件引き取る。
   途中で後任が交代した場合は、起動入力の系列をたどり、引き継ぎ記録の全件と現在の所有者を突き合わせる。
   個別に引き取る場合は、その子の前任を `predecessor_session_id` に指定し、`session_id` を加える。
   所有を引き取った後は、`agent-toolkit:process-wi/references/process-wi-lanes.md`「各段階の全初期通常レーン起動後の会話圧縮」の手順2で、横断状況を確認してから担当と待機対象を戻す。
   到着済みの上り通知と未受領の結果は `atk agents wait` で回収する。
   まだ到着していなければここで待たず、process-loopの固定の手順2へ進み、「待機」で `atk agents wait` を使って回収する。
   状態確認・中断・追送には既存の `show`・`kill`・`send_message` を使う。
   実行中のレーンへ再開・追加の指示を届ける時機は`agent-toolkit:process-wi/references/process-wi-additions.md`「処理中に確定した必須是正レーン」手順5に従う。
4. 検証・統合・公開の成功を再利用する。
   公開途中なら記録した公開OIDと稼働中のコミット識別子を照合し、未完の工程から続ける。
   dotfilesの公開反映からの再開では、同じ公開操作の記録にある対象ホストの公開OIDと配布経路を対で取得する。
   `docs/development/operations-services.md`の公開検収手順に沿って、`atk serve versions --published <公開OID> --published-branch <対象ホストの追跡系統>`で稼働中のバージョンを検収してから次の公開へ進む。
   共有サービスのバージョンと統括のMCP接続は別に検収し、CLIが選ぶ隔離領域だけが更新前のバージョンでも共有側を未反映とは判定しない。
   復元が済むまで引き継ぎ記録を保つ。
   再開直後の追加候補の確認には「取得済み候補の受領」を使う。

## 所有・継続・回収

1. 担当を起動する前に、WIキューと依存の状態から、ユーザーだけが出せる入力の不足で`blocked`となったAWIの現状を確かめる。
   未回答のUWIへの依存が未登録なら、`agent-toolkit:process-wi/references/process-wi-lanes.md`「採否の確定と終了区分」手順3のUWIの保存・依存の登録・`inbox`への差し戻しを先に行う。
   自分で調達できる入力の不足はこの回答待ちに含めず、通常の調査と再開へ渡す。
2. 所有は対象（`target`が示すoriginと系統の組）ごとで、所有待ちや準備失敗の対象を除いて独立した対象の処理を続ける。
   明示resumeと会話選択画面からの再開では、実際のworktreeと残っているwriterを確かめ、対象の所有を確定してから元の作業を続け、選ばれなかった対象へ結果を転用しない。
   リポジトリ担当・レーン担当の交代と同じ管理サービス内の世代移行は、delegateの「継続と新規起動」の手順9に従う。
3. 統括の交代では配下を保ち、通常終了の回収は単回実行とabort・ユーザーの中断に適用する。
   通常終了では、配下のwriterと公開の結果を回収する。
   中断時に続ける範囲は`agent-toolkit:process-loop/references/orchestrator-recovery.md`「中断と終了」に従う。
   通常終了では、統括自身も対象への書き込みを終えたことを確かめてから、セッション終了前に所有を解放する。
   対象ごとに `atk lane delete --session-id <レーン所有session> --repo <統合先worktree>` で回収する。
   異常終了で残った資源は、次の統括が「worktreeと資源」に従って判定する。
   完成結果とwriterの停止を確認した通常の終了では、選定が未統合でもbranchの変更が統合先にあれば回収する。
   続行予定、停止が未確認、dirty、使用中、未取込み、回収失敗の資源は保持する。
   回収の結果と理由をログへ残し、理由を解消したら`agent-toolkit:process-wi/references/process-wi-lane-resources.md`に従って元の判定モードで再試行する。
   候補の原本と再開情報は検収まで保つ。
4. `abort`、`abort-cancel`、`status`、`instruct`、`instruct-cancel`、`resume`、`resume-cancel`はOSアカウントごとに保たれる。
   `abort`と未消費の`instruct`は、稼働中の巡回会話へ次のツール実行後の通知として届く。
   `instruct`の消費と受信後の判断は`agent-toolkit:process-loop/references/orchestrator-runtime.md`「追加指示を受け取った時」に従う。

返す報告に含める項目: 対象ごとの担当の割当と理由、受領した返却、`agent-toolkit:process-wi/references/process-wi-all-repos-results.md`が定める結果と終了の項目。
