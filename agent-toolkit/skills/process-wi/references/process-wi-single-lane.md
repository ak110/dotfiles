# AWIの単一レーン処理

レーン間の調停を置かず、メインがAWIの選定・実装・採否と公開を担う。
実行レビューは別の担当が行う。
`/atk-mode process-wi single-lane`の手動起動で使う。
キュー、対象worktree、Gitと`atk`のCLI、独立コンテキストレビューの起動と受領が前提である。
前提がそろわなければ、提示されたWIの要求と計画の原稿をwriting-standardsに従って整える。
原稿と未実施の工程（実装・実行レビュー・公開）を区別して返し、残る工程は必要な機能がそろうホストへ渡す。

## process-wiの規定の読み替え

単一リポジトリの手動実行で、メインが主作業ツリーの書き込みと公開を直接担う。
この文書から参照した共通手順を使い、レーン担当・公開担当の起動と専用worktreeの手順は省く。
工程の責務はWIの工程の全体像（atk-modeが示す）、WIの契約はdraft-wiが持つ。

- メインがwrite-planで計画を作る場合は、ユーザー確認の要否と手段をconfirm-with-userで選ぶ。
  計画の起草後は「実行順」へ戻り、主作業ツリーで実装する。
- 処理対象WI一覧のstemは`dd-HHmm_process-wi-single-lane`とし、実行レビューのレビューイーはメインとする。
- Codex環境では、write-planの「処理対象WI一覧の起草を始める条件」が定めるUWIへの記録と暫定の判断の規則を本処理にも適用する。

## 処理の振り分け

「実行順」手順1の対応表へ、各項目の`詳細化要否`（選定と同じく`source`と詳細化済みの印で決まる）を書く。
write-planの「詳細化」に従い、印の無い `source: user` のAWIも、本文が十分ならそのまま計画に載せる。
同じファイル・節・主題を共有する項目は、`agent-toolkit:process-wi/references/process-wi-execution.md`「継続する工程」の手順2のとおり、まとめて実装・検証する。
保存済みの対応表をもとに、対象worktreeごとに今回着手する項目（マージ用AWIを除く）を列挙した処理対象WI一覧を1つ作る。
計画段階のレビューは省き、実装後の実行レビューで確かめる。
対応表のworktreeで実装し、専用worktreeは作らない。

## 不変条件

- メインが作業ツリーの書き込みを所有し、一部の書き込みを委譲先へ分担させる場合はdelegateの「作業ツリーの保護」に従う。
- 実行レビューは、実装を担当していない独立した担当が行う。
- 人間由来の変更で不採用とする範囲がある場合は、ユーザーの確認を得てから終える。
- 割当の集合は手順1で固定し、後続の未着手WIも対応表から外さない。
  単回実行であり、途中で加えるのはユーザーが明示した追加と、回答済みUWIからwrite-planの「詳細化」で作ったAWIに限る。
  他の新着と処理中に保存したWIはキューに残す。
- 対象worktreeごとに今回着手した項目を1件の実行レビューにまとめ、異なる対象worktreeの項目を同じ計画や実行レビューに混ぜない。

## 見つけた既存不良の扱い

`agent-toolkit:process-wi/references/process-wi-lanes.md`「処理中に見つけた不良の扱い」に従う。
直接修正の担当・基点は同節の手順4に従い、統合後の独立した修正は統合先の担当が現行のHEADで行う。

1. 実行レビューから返された差分外の既存不良は、exec-reviewの「返却に含まれる既存不良の受領」に従い、役割`add-wi`の専念型の投入担当へ渡す。
   同じ実行へ加えるとユーザーが明示した正式改善AWIは既存の対応表へ加え、同じworktreeで凍結済みの計画を保って追加の計画・実装・独立コンテキストレビューへ進む。
   保存済みの返却と計画・WIの原本を読み、実行全体の終了前に処置を検収する。
   元のレビューの収束やAWIの保存だけを是正の完了とせず、キューに残す正式対応は事実・残作業・再開条件を本文に保つ。
2. 公開工程（手順8）の開始前に見つけた不良は、観測した事象、進行への影響、直接修正する範囲を確かめる。
   必要な修正の後、観測結果、差分、検証結果、未完了の正式対応を`add-wi`の役割文書（委譲元向け）の要求として渡し、`source: process-wi`のAWIとして保存する。
3. この作業で混入させた不良と、初期選定した要求に属する類似箇所は、元の要求の範囲で是正する（独立した改善はWIとして保存する）。
4. 公開工程の開始後に見つけた不良も同節に従い、公開を妨げる不良と次のセッションを停止・遮断する不良をその場で直す。
   独立した不良の正式対応はWIとして保存し、追加統合後の再公開は`agent-toolkit:process-wi/references/process-wi-publishing-execution.md`「公開状態の検収と再起動」に従う。

## 実行順

計画、実装、実行レビューの進行と、起動と返却後の検収、`検証結果`の記録は`agent-toolkit:process-wi/references/process-wi-execution.md`の契約に従う。
この文書は対象の取得、worktreeの対応付け、公開を定める。

1. 取得と対応表:
   - 処理可能なWI（processable）の一覧と各WIの本文を取得する。
     初回の一覧に`--snapshot-output <開始時集合JSONの絶対パス>`を付ける。
     開始時の集合と新着の確認は`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」の単回実行の扱いに従い、同じ開始時の集合を保つ。
   - `atk wi show --pull --all --type=uwi --answered=yes --status=processable --target-repo=<対象リポジトリの絶対パス> --target-branch=auto`で回答済みのUWIの本文も取得する。
     `source: run-skill`のUWIも対象にし、扱いは`agent-toolkit:process-wi/references/process-wi-selection.md`「処理対象の決定」に従う。
     回答済みのUWIは実装前にmanage-wiの「回答済みUWIの取り込み」に従って終えるか処理対象へ加える。
   - 依存が未解決の項目は、依存元のWIがprocessableで同じ`target_repo`を対象とする場合だけ今回の実行に含めて報告する。
     依存元の状態変更や集合からの除外が必要な場合は、confirm-with-userで確認の要否を決める。
   - 対象worktreeごとに公開対象とベースブランチを明示し、`agent-toolkit:process-wi/references/process-wi-selection.md`「処理対象の決定」の開始時のCI点検をする。
     実装に着手する前に実際のCIの状況を照会し、失敗ログを取得して残工程への影響を判定し、既存の失敗は「見つけた既存不良の扱い」で扱う。
   - 「処理の振り分け」に従って計画の要否を判定してから、各WIの次の値を対応表にまとめる。
     ファイル名、保存された`target_repo`、Git操作に使うworktreeの絶対パス、そのworktreeの処理開始時のHEADの短縮OID、開始前の状態、`詳細化要否`、完了済みの工程と残工程である。
     後続の比較は元のレビュー結果を使う。
   - `agent-toolkit:process-wi/references/process-wi-selection.md`「集合確定直後の処理開始」に従い、`atk wi show`で保存された`target_repo`と対応worktreeのoriginの一致を確かめる。
     不一致は同書「処理対象の決定」の移転の判定と編集の規則に従い、移転の根拠が得られなければ両方の識別子と足りない根拠を報告し、移転が確定したら処理開始前に保存値と本文中の操作先をそろえる。
   - 対応表に記録するだけの通常AWIは `inbox` に保つ。
     対応表で今回着手する項目と後続を区別し、計画に入れる項目（計画なしなら実行する項目）だけを開始する。
     開始後の現行本文の取得と詳細化は `agent-toolkit:process-wi/references/process-wi-planning.md`「着手と更新版の記録」の順で行う。
     再開時も未着手の後続を開始せず、処置済みの項目は再び採否しない。
   - ユーザーの明示の追加、回答済みUWIから作ったAWIは対応表へ反映して比較の基準を更新する。
     集合の固定後の追加は`agent-toolkit:process-wi/references/process-wi-selection-additions.md`「処理対象WIの追加」の基準で扱う。
2. `atk wi`の`adopt`や`reject`に`--commit`を渡す場合は`--target-repo`に対象worktreeの絶対パスを、それ以外の操作では保存された`target_repo`を使う。
   Gitの起点の比較、実装、検証、commit、レビューには対応表のworktreeと開始時のHEADを使い、別のworktreeや複製元のHEADで代用しない。
3. frontmatterに`merge_branch`を持つマージ用AWIは計画・実装・実行レビューを省き、implementの「マージ用AWIの処理」に従って直接取り込んで終了する。
   対象worktreeごとに今回着手する通常AWIがあれば、`agent-toolkit:process-wi/references/process-wi-planning.md`「詳細化と計画の対象」「計画の起草」で必要な本文を詳細化し、計画を作る。
   計画のfrontmatterの`target_repo`と計画構造の自動チェックの`--work-dir`にはそのworktreeを指定する。
   対応表の今回着手する項目のうち計画に含めるものだけを `--expected-wi <WIファイル名>` で繰り返し指定し、一覧と一致することを実装前に確かめる。
4. 対応表のworktreeで、計画が列挙したWIの本文の`## 反映内容と反映先`と`## 完成条件`に従って実装する。
   - 本文の節を持つ保存済みの計画では、`agent-toolkit:write-plan/references/plan-legacy-formats.md`の対応表で節を読み替える（旧形式の節名はwrite-planの起動条件では届かないため）。
   - 完成条件の具体化、検証単位の選定、検証結果の保存、独立コンテキストレビューへの受け渡しは`agent-toolkit:process-wi/references/process-wi-execution.md`「継続する工程」に従う。
   - Git管理外のファイルを変える場合は、最初の変更の前に変更前の複製を作り、対応を引き継ぎ記録に残す。
   - commit履歴の整理で取得時のコミットが書き換わった記録の再利用は、exec-reviewの「根拠の書き方」に従う。
   - 互いの成果に依存しないworktreeの間では作業を並行して進めてよい。
   - commitはcommit-changesで作り、末尾に`WI: <WIファイル名>`の行を付ける（レビュー指摘の修正とCI修正のcommitも同じ）。
5. 保存済みの対応表から、対象worktreeで今回着手した項目を導き、1件の実行レビューを起動する。
   対応表の所在と`詳細化要否`は選定・計画と保存済みの返却で確かめる。
   処理対象WI一覧の絶対パスとそのworktreeの開始時のHEADを委譲プロンプトへ渡す。
   `cwd`、`開始時のHEAD`、レビュー指摘管理表、レビュー基準には同じworktreeの値だけを使う。
6. worktreeごとに`agent-toolkit:process-wi/references/process-wi-execution.md`「継続する工程」に従って指摘を収束させる。
   修正はメイン自身が行い、同じ開始時のHEADとレビュー指摘管理表を使い続ける。
7. 各計画の構造検査の成功を確かめてから計画バンドルを保存する。
8. 採否と公開:
   - 今回処置するWIだけを`adopt`か`reject`し、`adopt`ではmanage-wiの「終了」のcommitの対応付けを使う。
     通常AWIの採否には着手時のWI本文のリビジョンを `--expect-revision` で指定する。
     更新されていた項目だけ現行本文を読み直し、判断を確かめる。
     採否は公開前に確定し、CIの待機の後へ延ばさない。
   - worktreeごとにcommit-changesを読み、publish-changesに従って公開する。
     複数群を合わせた場合は、初回の候補push前に対象リポジトリの公開前検証に従い、合わせた最終候補に対応する検証証拠をメインが受理する。
     証拠が無いか一致しなければ候補を送らず、最終候補で検証する。
   - 複数のリポジトリが対象なら成果物間の依存順を守り、互いに独立したリポジトリのpushを先に全て終えてからCIの監視を並行して始め、全ての実行識別子の終了を待って結果を個別に回収する。
     待機中の操作はdelegateの「待機中の先行実施」で決め、CIの成功を前提とする公開後の操作はその対象の成功後に行う。
   - 開発マシンで動く常時稼働サーバーへの反映は、report-to-userの「常時稼働サーバーへの反映」の条件を満たす場合にCIの待機と並行して始める。
     反映したHEADの一意な短縮OID、反映コマンドの終了ステータス、稼働確認の結果を完了報告へ渡す。
   - Claude Codeでpush後のCIの監視を待つ前に、delegateの待機の手順を読む。
     CIの待機のために会話圧縮を一律に手動で予約せず、host-claude-codeの「長時間待機前の会話圧縮」の条件付きの自動予約とホスト標準の圧縮に任せる。
     起動済みの`wait_ci.py`のバックグラウンドタスクを保ち、フォアグラウンドを占有せずにターンを終え、完了通知を受けた後に同じ入力と保存出力からCIの結果を回収する。
   - 中断や会話圧縮の後は、注入された要約を起点に計画、WI、資源の登録、CIの監視出力、担当別の引き継ぎ記録から状態を復元し、要約に書かれた作業順などで選定の集合を置き換えない。
     process-loopの中断で退避した成果は、各WIの再開記録が指すWIごとの一時commit（`agent-toolkit:process-loop/SKILL.md`「中断と再開」）から読む。
   - 公開後に追加の修正を統合して再公開する場合は、`agent-toolkit:process-wi/references/process-wi-publishing-execution.md`「公開状態の検収と再起動」に従う。
9. 報告の前に、`agent-toolkit:process-wi/references/process-wi-observation.md`「報告前に確かめる保存状態」を適用する。
   初回・直接処置・追加・延期の全対象について、現在のキューと保存済みの採否・再開条件の一致を確かめ、未達は未達として報告する。
   一時的に作ったレビュー指摘管理表は、正式な保存か回収の契約に従って処理する。
   メインは成果・検証・公開の結果をreport-to-userの作業完了報告へ1回にまとめて送り、終了処理まで行う。

返す報告に含める項目: 対応表（`詳細化要否`と省略理由を含む）、計画と実行レビューの結果、採否と公開・CIの結果、反映の結果、残工程と再開条件、保存状態の確認結果。
