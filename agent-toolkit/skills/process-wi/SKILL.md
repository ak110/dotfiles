---
name: process-wi
argument-hint: "[single-lane|all-repos]"
description: >
  ユーザー・`atk run-skill`・`atk wi process-loop`が`process-wi [single-lane|all-repos]`を名指しした時に、
  対象リポジトリのAWIを選定から実装・レビュー・公開まで自律で進める。レーン担当として起動された時も使う。
---

# AWIの処理

このスキルは、対象リポジトリのAWIを自律モードで選定・実装・実行レビュー・統合・公開まで進め、ユーザーにしか決められない事項だけをユーザーへ渡す。
ユーザーの入力か`atk run-skill`・`atk wi process-loop`の起動入力が名指しした時に使う。
手動の入口は`/atk-mode process-wi [single-lane|all-repos] [追加指示]`で、継続して処理する時はprocess-loopの巡回の責任者が配分と進行を担う。
メインの責任と担当の境界は`agent-toolkit:atk-mode/SKILL.md`「入口ごとの役割」に従う。
メインはモードを選び、「不変条件」と「メインが読む対象の境界」を守りながら、工程ごとに下の「工程と手順書」が示すreferencesを読んで進める。
メインが定期報告の通知を受けたら、`agent-toolkit:report-to-user/references/progress-reporting.md`「端末別の定期報告」に従う。

## モードの選択

引数の最初の語を確かめ、共通の工程を始める前にモードを1つ選ぶ。
先頭の語が完全一致する時だけモードとして消費し、残りを追加指示として保つ（先頭の空白と語の区切りには空白・タブ・改行を使える）。

- `single-lane`: メインが主作業ツリーで1つの流れとして処理する。
  手順は`agent-toolkit:process-wi/references/process-wi-single-lane.md`にある。
- `all-repos`: 登録全体をまとめて進め、対象リポジトリごとに専用ブランチとworktreeを使う作業へ割り当てる。
  手順は`agent-toolkit:process-wi/references/process-wi-all-repos.md`にある。
- それ以外の語か引数なし: 選定したAWIを同じ専用ブランチとworktreeで扱う作業のまとまり（レーン）へ分ける。
  引数全体を追加指示として扱い、「実行順」に従う。

どのモードでも、選定を担当するメインは実行開始時刻とタイムゾーンを既存の作業記録（引き継ぎ記録や進捗記録など、圧縮と再開の後に読み戻す記録）へ残し、all-reposでは統括の巡回開始時刻を各対象の作業記録へ引き継ぐ。
キュー、対象リポジトリ、Gitと`atk`のCLI、担当の起動と終了結果の受領がそろわない環境では、提示されたWIから要求、依存関係、確認事項を整理した下書きをwriting-standardsの基準で書いて返す。
キューの状態の更新、実装、検証、統合、公開は、必要な機能がそろったClaude CodeかCodexで行う。

## 工程と手順書

各工程の手順はreferencesに分けてある。
その工程に入る時に該当するファイルを全文読む。
本文の不変条件だけでは、各工程の入力・返却・失敗時の扱いを決められないためである。

- 選定を始める時と、明示された目標から実行する時は`agent-toolkit:process-wi/references/process-wi-selection.md`に従う。
  レーン分け、内部担当の同時数、巨大WIの判定は`agent-toolkit:process-wi/references/process-wi-selection-allocation.md`にある。
- 選定YAMLを生成する時は`agent-toolkit:process-wi/references/process-wi-selection-format.md`の書式で書く。
  生成済みの選定YAMLや再開記録を読む時も、同じファイルの「欄の意味」で欄を解釈する。
  保存済みの旧形式の見込み欄を読む時だけ`agent-toolkit:process-wi/references/process-wi-selection-estimates.md`を読む。
- 含めた理由・除外した理由・選定の構成を尋ねられたら、`agent-toolkit:process-wi/references/process-wi-selection-explanation.md`に従って説明する。
- 対象がGitHub上にある時は、選定の前に`agent-toolkit:process-wi/references/process-wi-review-audit.md`で自動コードレビュー監査の要否を決める。
- レーンの専用worktreeを作成・再利用・回収する時と、後段レーンの先行調査をする時は`agent-toolkit:process-wi/references/process-wi-lane-resources.md`に従う。
- レーンの起動・実装と採否は`agent-toolkit:process-wi/references/process-wi-lanes.md`、統合・回復・完了は`agent-toolkit:process-wi/references/process-wi-lane-integration.md`に従う。
  統合の許可は`agent-toolkit:process-wi/references/lane-receipt.md`、指示と完了の検収は`agent-toolkit:process-wi/references/lane-integration-receipt.md`に従う。
  担当からの返却の受領と検収の条件は`agent-toolkit:process-wi/references/lane-receipt.md`にある。
- レーン担当として計画・実装・実行レビュー・統合準備を進める時は`agent-toolkit:process-wi/references/process-wi-execution.md`に従う。
  統合の引数、manifest、計画の最終化、AWIの終了は`agent-toolkit:process-wi/references/lane-integration-format.md`にある。
- 不良・是正要求・改善を観測か受領した時は、`agent-toolkit:process-wi/references/process-wi-lanes.md`「処理中に見つけた不良の扱い」で、その場で直すかWIとして保存して選定へ渡すかを決める。
- 常駐の取り込み契機（起動・交代・再開、枠の空き、new_workの項目、点検担当の通知、公開単位の検収、保存済みWIの受領）では、`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」で新着・未着手のWIを判定する。
- 処理対象WIを加える時は`agent-toolkit:process-wi/references/process-wi-selection-additions.md`に従う。
- 必須是正レーンを足す時、同一主題の追加指示を受けた時、上流へ投入する時は`agent-toolkit:process-wi/references/process-wi-additions.md`に従う。
- 修正commitが必要なCI失敗か全体検証の失敗を扱う時は`agent-toolkit:process-wi/references/process-wi-ci-fix.md`に従う。
- 公開工程を始める時は`agent-toolkit:process-wi/references/process-wi-publishing.md`に従う。
- 延期adopt、反映後の観測、報告前の保存状態の確認は`agent-toolkit:process-wi/references/process-wi-observation.md`に従う。
- 常駐の統括が進行を点検し、担当の着手・再開と成果を確かめる時は、`agent-toolkit:process-wi/references/progress-evidence.md`の証拠を使う。
  点検ごとに全ログを読み直さず、正式な結果で分からない点だけを調べるためである。
- 採用済みAWIの効果を確認待ちとして記録・観測する時は、`agent-toolkit:process-wi/references/effect-records.md`の`effect_check`の形式で書く。
- frontmatterに`merge_branch`を持つマージ用AWIは、implementの「マージ用AWIの処理」で取り込む。
- 検証対象を選ぶ時は、単一レーンでも複数レーンでも「検証環境」に従う。

作業契約の作成・更新と工程境界での要求と成果の確認はwork-contractが扱う。
WIから受入までの工程の責務と受け渡しを確かめたい時は、`agent-toolkit:atk-mode/references/workflow-phases.md`を読む。

## 用語

atk-modeの用語（選定工程・レーン工程・公開工程、処理対象WI一覧、レビュー指摘管理表）に加え、この作業では次の語を使う。

- **メイン**: メインエージェント。
- **処理対象WI**: メインが選定で確定し、選定原本に載せたAWIの集合。
  ユーザーの明示の追加、明示された目標から具体化した必要作業、常駐中に取り込んだWIも含む。
- **レーン担当**: 専用ブランチとworktreeで扱う作業の計画、実装、レビュー指摘の修正、履歴の統合、主作業ツリーへの統合を同じスレッドで担う担当。
  担当の種別にはレーン担当、実装担当、レビュー修正担当、CI修正担当があり、区分は`agent-toolkit:delegate/references/exec-lane-contract.md`「操作区分」で決まる。
- **主作業ツリー**: マージ先のbranchをcheckoutしている作業ツリー。
  process-loopとall-reposでは、統括が対象リポジトリと系統ごとに準備した作業ツリーを指し、統括自身の起動cwdとは区別する。
  この作業ツリーはマージ先のbranchの代わりに、それを追跡する専用branch（`worktree-`で始まる名前）をcheckoutしている。
  publish-changesの公開状態の4項目のうちbranch名の項目は、`# branch.upstream`がマージ先のbranchの追跡refであることで確かめる。
  公開用に別のbranch名が必要な場合もHEADを切り替えずに`git push <remote> <ベースブランチ>:refs/heads/<公開用branch>`で送り、中間commitの検証などで切り替えた場合は工程の終わりに専用branchへ戻す。
- **公開担当**: 公開工程（push、CI、検証の失敗の修正、プロジェクト固有の公開後の操作、延期adoptなど）を担う委譲先。
  委譲の範囲は`agent-toolkit:process-wi/references/process-wi-publishing-execution.md`「公開担当の起動と並行工程」で決まる。

## 不変条件

- 処理対象WI一覧を作るかどうかは、write-planの「処理対象WI一覧を作る条件」を取得してから、AWIごとに本文と現物で判定する。
  計画が必要な項目は実装前に起草し、追加分は確定済みの計画から分ける。
  計画が不要ならWIを実装とレビューの基準にする。
- 計画の事前レビューは置かず、実装の後に各計画を最終の実装HEADで、要件と外部仕様の水準の実行レビューで確かめる。
- 専用worktreeへの書き込みはレーン担当が持ち、主作業ツリーへの書き込みは統合の時に限る。
  例外は、メインが`agent-toolkit:process-wi/references/process-wi-additions.md`「同一主題の追加指示」で引き取った場合である。
  担当の範囲の一部を委譲する場合も作業ツリーを保護し、計画、検収、commitの対応の記録、統合、メインへの返却はレーン担当が責任を持つ。
- ユーザー由来の要求の全部か一部を不採用にする場合は、先にユーザーの確認かUWIの回答を得てから採否を確定する。
- 選定で確定した処理対象WIを最後まで処理する。
  常駐の候補は`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」に従って取り込み、CLIが未終了WIから算定する上限でレーン数を増減する。
  手動の単回実行では初回のready一覧を保ち、明示の追加と目標に必要な作業以外の新着はキューに残す。
  追加は`agent-toolkit:process-wi/references/process-wi-selection-additions.md`「処理対象WIの追加」の対象に限り、元の選定結果へ追記してレーンへ渡す。
- 対象リポジトリへpushするのは公開担当だけとする。
  前回の公開の後に新しい成果を統合した場合は、追加差分で公開担当を起動し直す。
  その時点のベースブランチを通常どおりpushし、pushしたcommitのCIの通過を検収する（`agent-toolkit:process-wi/references/process-wi-publishing-execution.md`「公開状態の検収と再起動」）。
- 処理対象WI一覧とレビュー指摘管理表は、参照する全ての工程を終えてから片付ける。
  レーンの専用branchと専用worktreeは、`agent-toolkit:process-wi/references/process-wi-lane-resources.md`「レーンworktreeの扱い」の時点で、所有登録とGit状態を確かめ直してから回収する。
- メインの作業ディレクトリが実行環境の隔離worktree（Claude Codeの`EnterWorktree`など）の中にある場合は、専用worktreeの作成と回収が対象リポジトリのGit共通ディレクトリを変えるため、隔離を解いてから次へ進む。
  巡回セッションが用意した統合先worktreeは、レーンの隔離解除の対象から外れる。

## 実行順

複数レーンの処理は次の順に進め、各レーンの担当は`agent-toolkit:process-wi/references/process-wi-execution.md`の契約で計画から統合まで完遂する。
all-reposの統括が対象worktreeで処理する場合は、`agent-toolkit:process-wi/references/process-wi-all-repos.md`「取得済み候補の受領」の契約を確かめてから、対象worktreeごとに同じ順に進める。

1. `agent-toolkit:process-wi/references/process-wi-selection.md`「直前の同期結果の検分」と「処理対象の決定」の開始時のCI点検で、このセッションで処理を完遂できるかを判定する。
   手動起動でもall-reposでも、実装に入る前に公開対象とベースブランチのCIの状態を確かめる。
2. 同書「自動コードレビュー監査」で監査の要否を判定して必要な監査を起動し、その終了を待たずにメイン自身が対象を選定して、集合を確定した直後に処理を始める。
   all-reposの統括は初回の候補を使い、選定を別の担当へ委譲することは避ける。
   監査の結果が一部の候補の判断に必要な場合は、その判断だけを待ち、独立した候補の選定と開始できるレーンの起動を進める。
3. `agent-toolkit:process-wi/references/process-wi-lanes.md`「レーンと資源」に従い、初回と着手条件が変わった時に、選定要約と実際の起動結果を照合する。
   着手できるレーンに担当がいなければ、資源を準備して起動する。
   frontmatterに`merge_branch`を持つマージ用AWIは、implementの「マージ用AWIの処理」に従って取り込み、公開工程へ合流する。
   手動の実行ではレーンを割り当てずにメインが直接取り込み、巡回（process-loop）ではレーンへ割り当ててレーン担当が取り込む。
   Claude Codeでは、各段階の最初の起動を全て終えてから、同書「各段階の全初期通常レーン起動後の会話圧縮」へ進む。
4. メインは各レーンからのユーザー判断の通知を中継し、レーン間の書き込み競合と依存を調停する。
5. `統合準備完了`を返したレーンには、`agent-toolkit:process-wi/references/lane-receipt.md`「統合の許可」に従い、選定結果の`先行レーン`が全て統合済みなら`統合許可`を出す。
   各レーンは`atk lane integrate`で統合から計画の最終化、AWIの終了、選定結果への統合済みの記録までを終え、メインは返された`統合完了`を同書「統合の指示と受領」の受領条件で検収する。
6. 処理中に加えた処理対象WIも、`agent-toolkit:process-wi/references/process-wi-additions.md`「処理中に確定した必須是正レーン」で既存のレーンへ割り当て、同じレーン担当のスレッドで収束させて統合する。
7. 常駐の統括は統合済みの公開単位から、手動の単回実行は全てのレーンと監査の処置の確定後に、`agent-toolkit:process-wi/references/process-wi-publishing.md`に従って公開と報告を完遂する。
   常駐ではprocess-loopの固定の手順で取り込みと公開を続け、交代はall-reposの「統括の交代」で判定し、終了はprocess-loopの「中断と再開」の条件に限る。

## 検証環境

検証する担当は検証の対象を選ぶ前に、`atk config repos`の`repositories`で対象リポジトリの`platforms`を確かめる。
実行中のOSが含まれなければ、ローカルではそのOSで行えるコンパイルなどの検査だけを行い、テストの合否は登録されたOSのCIで判定する。
含まれるOSでは従来どおりローカルで検証する。
OSの指定が無い登録はLinuxとWindowsの両方を対象とし、必要な検証を省く理由に使うことは避ける。

## 系統を登録したリポジトリ

`atk config repos list`で`branches`を持つリポジトリは、継続して作業が入るoriginのブランチ（系統）ごとに処理する。
処理中の系統は、all-reposの統括が扱う対象では対象要素の`target_branch`、手動起動では起動した作業ツリーが追跡するブランチである。
規範の「ベースブランチ」は処理中の系統のブランチを指し、候補の取得、レーンの作成と統合、push、CIの確認、公開状態の検収はそのブランチを対象にする。
系統ごとの作業ツリーではローカルのブランチ名がリモートのブランチ名と異なるため、pushは`git push --dry-run --porcelain origin <ベースブランチ>:refs/heads/<系統>`で到達先を確定し、同じrefspecで実行する。
公開状態の4項目のうちブランチ名の項目は、`# branch.upstream`が`origin/<系統>`であることで確かめる。
処理中に投入するUWIとAWIは`atk wi add --target-branch <系統>`で処理中の系統を宛先にする。
両方の系統に必要な修正のAWIは、取り込み元の系統を宛先にする（draft-wiの「投入と取得」の規定）。
GitHub CopilotのレビューとDependabotアラートの監査はリポジトリ単位の作業のため、`default_branch`の系統（系統を省略したWIの宛先）の処理だけが行う。

## メインが読む対象の境界

1. メインは選定の時にAWIとUWIの原文を読み、選定の後は構造化した出力、計画が列挙したWIの本文、工程境界の出力、レビュー指摘管理表の状態、統合結果を主に読む。
   他の節や実装差分は、エスカレーション、ユーザーへの対応、レビューの収束、メイン自身の調査・修正に必要な時に読み、レーン担当と実行レビューの担当の判断を同じ本文から組み立て直すことは避ける（努力目標。判断の重複を防ぐ）。
   統合時の文書変更のうち今回分の照合と累積からの再取得は、`agent-toolkit:process-wi/references/lane-integration-receipt.md`に従う。
2. 処理対象WIに含めた理由、除外した理由、選定の構成を尋ねられた時は、`agent-toolkit:process-wi/references/process-wi-selection-explanation.md`に従い、保存済みの選定結果と判断の内容から根拠と適用の限界を説明する。

## 一時停止

ユーザーが明示的に一時停止を求めた時だけ使う手順であり、通常の待機や工程の区切りとは別の状態として扱う。
「続けて」「寝るので進めて」など継続を求める発話では止めない。

1. 安全な区切りで止める。
   実行中の原子的な工程は終えるか取り消し、新しい工程と担当は起動しない。
   起動済みの担当にも一時停止を伝え、終了結果を回収してから解放する（`stop`は終了結果も破棄するため）。
2. 一時停止のためだけに、取り消しの難しい操作（push、PRの作成、WIの状態の変更、資源の回収）は行わない。
3. 作業を失わない形で残す。
   未統合の差分は各担当のworktreeとbranchに残し、選定YAML、計画、引き継ぎ記録の保存状態を確かめる。
4. 再開の記録を会話の外へ書く。
   書き方は`agent-toolkit:work-contract/references/continuing-work.md`「圧縮と再開の後の復元」に従う。
   工程・検証結果・再開位置は、選定・WI・計画と保存した出力から戻す。
5. ユーザーへ、工程の中の現在位置、保存済みのものと会話の中にしか無いもの（パスで示す）、作ったcommitと作業ツリーがcleanかどうか、再開の最初の操作を伝える。
   これは一時停止の連絡であり、作業完了報告とは別に扱う。

## 終了

工程の区切りは確認の理由から外し、ユーザーの判断が本当に必要な事項だけを確認待ちにして、その判断を待たずに進められる工程は続ける。
回答がすぐに得られない確認事項は、confirm-with-userの「未確定判断の保留と暫定判断」で暫定判断を置いて進める。
作業完了の報告を所有するメインは、この作業で作ったcommitを公開してからreport-to-userに従って報告する。
常時稼働サーバーへの反映は統括の公開の流れで担当し、反映が必要な公開担当はreport-to-userの「常時稼働サーバーへの反映」で反映し、反映と稼働確認の結果を返す。
公開工程の承認スコープは、選定工程で判別した結果を`agent-toolkit:process-wi/references/process-wi-selection-finalization.md`「公開工程の承認スコープ」に従って使う。

返す報告に含める項目: 処理対象WIごとの採否と公開のcommit、確かめた範囲、未達と見送りの理由と再開条件、ユーザーの判断が必要な事項、適用した手順書。
