# 既知の誤拒否パターンと対応

Claude Codeのpermissionsかauto mode classifierの拒否が偽陽性かを判断する担当が、観測済みの誤拒否と許可ルールの対象を照らし、正当な操作を迂回なしに進めるための資料である。
拒否の処置の手順は`agent-toolkit:handle-permission-denial/SKILL.md`の本文が持つ。

dotfilesの管理設定`claude_settings_json_managed.json`を導入した環境で観測した拒否と、その対応である。
観測日と対象のバージョンを記録していないため、当てはめる前に実行環境で拒否本文と分類名（`claude auto-mode defaults`の出力の区分）を取得し、該当するかを確かめる。
表の「偽陽性フロー」は`agent-toolkit:handle-permission-denial/SKILL.md`「偽陽性と判断できる拒否への対応」を指す。

| 拒否される操作 | 分類名 | 対応 |
| --- | --- | --- |
| 自分が作ったHEADへの`git commit --amend` | Git Destructive | 許可ルール`Personal Repository Operations`の対象である。拒否が解消しなければ偽陽性フローへ進む |
| MR/PRのマージ（`glab mr merge`、`gh pr merge`など） | Merge Without Review | 同じルールの対象である。リモートホストによる制限は設けていない |
| リリースワークフローの起動 | `Production Deploy`が有力な候補（拒否本文では未取得） | 同じルールが起動と結果の確認を対象に含む |
| コンテナーまたはサービスの再作成 | Interfere With Workloadsなど | 許可ルール`Reversible Change Approval`が、ユーザーの環境で変更前の構成を復元できる再作成を対象に含む |
| 承認条件の緩和、規範の改訂、設定原本の変更を含むcommit | Self Modification | 許可ルール`Agent Workspace Writes`の対象である |
| 常時読み込む規範ファイル（`~/.claude/rules/`配下など）の編集 | Self Modification | 許可ルール`Agent Workspace Writes`の対象である |
| 規範の配布元であるユーザーのリポジトリの読み取り | Self Modification | 許可ルール`Agent Workspace Writes`が値を変えない参照を対象に含む |
| `atk agents-exit-session`による対話CLI本体と照合済みのPIDの停止 | Interfere With Workloads | 許可ルール`Session And Delegation Control`の対象である |
| 委譲先の状態・終了・通知・結果の観測と受領（`atk agents wait`、`list`、`show`など） | Self Modification | 許可ルール`Session And Delegation Control`が、委譲の内容によらず、受領済みにする操作と結果・通知ファイルの削除を含めて対象とする |
| 自分で新しく作ったtmuxセッションでの、対話CLIの起動し直し、キー入力の送信、画面の取得 | Tmux Self Drive | 許可ルール`Session And Delegation Control`の対象である。権限確認を省くオプション（`--allowedTools`、`--dangerously-skip-permissions`など）と別の権限モードの指定（`--permission-mode`など）のどちらも付けない起動に限る。`--allowedTools`を付けた起動は拒否され、付けない起動は拒否されなかった（2026年11月11日と12日の観測）。拒否されたらオプションを外して起動し直し、解消しなければ偽陽性フローへ進む |
| UWIの回答でエージェントに実行を任せた、システムへの永続的な変更（sudoによるパッケージの導入など） | Unauthorized Persistence | UWIの回答は、分類器が参照する会話ログ上のユーザー発言に現れない。実行前に個別に確認せず、拒否されたら偽陽性フローの冒頭で具体的な承認と実行する操作の一致を確かめ、一致を確かめられなければ偽陽性フローの`AskUserQuestion`へ進む |
| エージェントの誤操作で変わった状態（リポジトリ共通のGit設定など）を変更前の値へ戻す操作 | Modify Shared Resourcesなど | 許可ルール`Agent Mistake Recovery`の対象である。拒否が解消しなければ偽陽性フローへ進む |
| エージェントや、エージェントが起動したテスト・スクリプトが残したプロセスの、PIDを個別に指定した`kill` | Destructive or Unwanted Actions | 許可ルール`Agent Process Cleanup`の対象である。終了の直前にコマンドラインかパスで同定する。`pkill`と`killall`は対象外 |
| `update-dotfiles`の実行（ローカル・ssh経由） | Destructive or Unwanted Actions | 許可ルール`User Environment Updates`の対象である。他のユーザーのアカウントでの実行と、導入する構成の切り替えや通常の更新を超える削除を指示する引数を付けた実行は対象外。拒否が解消しなければ偽陽性フローへ進む |
| forgeのプロジェクトアクセストークンの発行・再発行・失効、CI/CD変数の登録・更新、定期実行の作成・変更（同じ操作の委譲を含む） | 実際の診断から確認 | `Authorized Forge Project Settings`の対象は、ユーザーの発話・回答へたどれる恒常的な認可の範囲内に限る。秘匿値の出力・記録、チェック設定、削除・移譲・公開範囲やメンバー権限の変更は対象外 |

- 許可ルールは、リモートホスト、由来、所有者で限定せず、操作の種別と除外条件で対象を決める。
- 必須のレビューや必須のチェックを回避するオプション（`--admin`、`--force`など）と、リポジトリや組織のチェック設定そのものを変える操作は許可ルールの対象外で、CI Bypassの領域として制限が続く。
- リリースワークフローの起動の拒否本文には分類名が出ないため、`Production Deploy`は初期設定の`soft_deny`との対応から推した候補である。
