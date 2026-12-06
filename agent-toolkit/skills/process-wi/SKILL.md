---
name: process-wi
argument-hint: "[single-lane|all-repos]"
description: >
  ユーザーか`atk run-skill`が`process-wi [single-lane|all-repos]`を名指しした時に、
  対象リポジトリのAWIを選定から実装・レビュー・公開まで自律で進める。レーン担当として起動された時も使う。
---

# AWIの処理

このスキルは、対象リポジトリのAWIを自律モードで選定・実装・実行レビュー・統合・公開まで進め、ユーザーにしか決められない事項だけをユーザーへ渡す。
手動の入口は`/atk-mode process-wi [single-lane|all-repos] [追加指示]`である。
継続して処理する時はprocess-loop（`atk wi process-loop run`）のオーケストレーターが選定と配分を担い、起動したレーン担当は`exec`の役割文書と本書のレーン工程に従う。
メインの責任と担当の境界は`agent-toolkit:atk-mode/SKILL.md`の「入口ごとの役割」に従う。
CLIの引数・入力ファイルの書式・出力の欄は文書に写さない。
`atk <コマンド> --help`、入力検査のエラーが示す次の操作、雛形の出力に従う。

## モード

引数の先頭の語が完全に一致する時だけモードとして消費し、残りを追加指示として保つ。

- `single-lane`: メインが主作業ツリーで1つの流れとして処理する。
  レーン担当の手順をメイン自身が行う（`agent-toolkit:process-wi/references/lane-execution.md`）。
- `all-repos`: 登録全体をまとめて進め、対象リポジトリごとに専用ブランチとworktreeを使う（`agent-toolkit:process-wi/references/orchestration.md`）。
- それ以外か引数なし: 選定したAWIを、同じ専用ブランチとworktreeで扱う作業のまとまり（レーン）へ分ける。

## 担当と読む資料

| 担当・場面 | 読む資料 |
| --- | --- |
| メイン・オーケストレーター: 選定工程、レーン分けと配分、処理中の取り込み、進行の観測、反映後の観測、all-repos | `agent-toolkit:process-wi/references/orchestration.md` |
| レーン担当: レーン工程（詳細化と計画、実装、実行レビュー、統合準備、再開） | `agent-toolkit:process-wi/references/lane-execution.md` |
| 統合する担当と、統合を許可・検収するオーケストレーター | `agent-toolkit:process-wi/references/integration.md` |
| 公開担当、CI失敗を直す担当 | `agent-toolkit:process-wi/references/publishing.md` |
| 自動コードレビュー・Dependabotアラートの監査 | `agent-toolkit:process-wi/references/review-audit.md` |

その工程に入る時に該当する資料を全文読む。
frontmatterに`merge_branch`を持つマージ用AWIは、implementの「マージ用AWIの処理」で取り込む。

## 用語

- **処理対象WI**: メインが選定で確定し、選定原本に載せたAWIの集合。
  ユーザーの明示の追加と、明示された目標から具体化した作業を含む。
- **レーン担当**: 専用ブランチとworktreeで、計画、実装、レビュー指摘の修正、統合までを同じスレッドで担う担当。
  担当の種別と操作区分は`agent-toolkit:delegate/references/exec-lane-contract.md`で決まる。
- **主作業ツリー**: マージ先のブランチを追跡する作業ツリー。
  all-reposでは、オーケストレーターが対象リポジトリと系統ごとに準備した作業ツリー（`worktree-`で始まるブランチ）を指す。
- **公開担当**: push、CI、検証の失敗の修正、公開後の操作、延期adoptを担う委譲先。

## 不変条件

回復できない害を防ぐ境界であり、効率のために越えない。

- 処理対象WIを最後まで処理する。
  規模や所要の自己推定を、省略・停止・先送り・分割の理由にしない。
- ユーザー由来の要求の全部か一部を不採用にする場合は、先にユーザーの確認かUWIの回答を得てから採否を確定する。
- 計画の事前レビューは置かない。
  実装の後に、各計画を最終の実装HEADで、要件と外部仕様の水準で実行レビューする。
- 専用worktreeへの書き込みはそのレーン担当だけが行う。
  主作業ツリーへの書き込みは統合の時に限る。
- 対象リポジトリへpushするのは公開担当だけとする。
  前回の公開の後に新しい成果を統合したら、追加差分で公開担当を起動し直す。
- 処理対象WI一覧とレビュー指摘管理表は、参照する全ての工程を終えてから片付ける。
  レーンの専用ブランチとworktreeは、所有登録とGit状態を確かめ直してから`atk lane delete`で回収する。
- メインが実行環境の隔離worktreeの中にいる場合は、レーン資源の作成と回収の前に隔離を解く。

## 系統と検証環境

- `atk config repos list`で`branches`を持つリポジトリは、originのブランチ（系統）ごとに処理する。
  「ベースブランチ」は処理中の系統を指し、候補の取得、レーンの作成と統合、push、CI、公開状態の検収はそのブランチを対象にする。
  GitHub CopilotのレビューとDependabotの監査は`default_branch`の系統の処理だけが行う。
- 検証する担当は、`atk config repos`の`platforms`に実行中のOSが含まれなければ、そのOSで行える静的な検査だけをローカルで行い、テストの合否は登録されたOSのCIで判定する。
  OSの指定が無い登録はLinuxとWindowsの両方を対象とする。

## 一時停止

ユーザーが明示的に一時停止を求めた時だけ止める。
「続けて」「寝るので進めて」など継続を求める発話では止めない。

- 実行中の原子的な工程は終えるか取り消し、新しい工程と担当は起動しない。
  起動済みの担当には一時停止を伝え、終了結果を回収してから解放する。
- 一時停止のためだけに、push、PRの作成、WIの状態の変更、資源を回収しない。
- 未統合の差分は各担当のworktreeとブランチに残し、再開の記録を`agent-toolkit:work-contract/references/continuing-work.md`に従って会話の外へ書く。

## 終了と報告

工程の区切りは確認の理由にしない。
回答がすぐ得られない確認事項は、confirm-with-userの「未確定判断の保留と暫定判断」で暫定判断を置いて進める。
作業完了の報告を所有するメインは、この作業で作ったcommitを公開してからreport-to-userに従って報告する。

返す報告に含める項目: 処理対象WIごとの採否と公開のcommit、確かめた範囲、未達と見送りの理由と再開条件、ユーザーの判断が必要な事項。
