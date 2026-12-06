# dotfiles環境の振り返り観点

`/atk-mode review-session`でdotfilesの所要、再発、配布物の問題を分析するメインが使う。
目的は、実際の観測から律速区間と再発の対策を選び、後続のdotfilesの運用を改善することにある。
所在は `atk run-script session-review-prepare` のJSONの `reference_document` で取得する。

## セッションの所要時間目標

次の目標値と計測範囲は、`github.com/ak110/dotfiles`を処理の対象に含む`agent-toolkit:atk-mode`の作業`process-wi`のセッションへ適用する。
本リポジトリで同スキルを起動したセッションと、`atk wi process-loop`が別のディレクトリで起動するオーケストレーターのセッションのうち本リポジトリを対象に含むものが該当し、それ以外の作業は目標値の適用から除く。

- 所要時間はWIごとに選定（取り込み）から、そのWIを含む公開の反映検収までを数える。
  公開・CI・ユーザー再開の待ちも含め、対象WIの取り込み前と反映検収後の待機や振り返りは含めない。
  内訳の分析は`agent-toolkit:review-session/references/review-session-cost.md`「所要時間の分析と改善」に従う。
- 処理したAWIの件数によらず、WIの取り込みから反映検収まで3時間以内を目標とする。

起動方法と目標超過の有無によらず、WIごとの内訳から品質を保った高速化を検討する。

- 目標内なら記録の照会結果で提案の要否を判断する。
- 超過時は律速区間へ作用する再発防止策の採否と必要な処置を確定する。
  所要時間の超過はC・Dの問題であり、`agent-basics:bugfix/references/prevention.md`「害と費用の比べ方」で扱う。
  超過の区間に品質を下げた手戻りなどQに影響する問題が含まれる場合も、その問題を同節で扱う。
- 適切に並列化されていれば全体の処理件数が所要時間へ与える影響は小さいという前提で、並列化の成立条件と律速区間を調べ、件数の増加自体を超過の原因や許容の理由にしない。
  過去の対策との比較は`agent-toolkit:review-session/references/review-session-analysis-judgment.md`「原因と対策」に従う。

選定の完了条件は、`.claude/skills/develop-dotfiles/references/process-wi-duration.md`「所要時間と完了条件」に従う。

## 再発の集計

batchでは、対象にdotfilesの作業が含まれる場合に、再発の記録を原因ごとに数える。
2026年11月22日以降の記録は、`git -C <dotfilesの作業ツリー> log -E --grep='^再発: ' --format='%h%n%b'`で列挙する。
各行が指す元の対策のcommitを原因の単位とする。
それより前の記録は、削除前の障害事例集の`再発`行である。
削除したcommitを`git -C <dotfilesの作業ツリー> log -1 --format=%H --diff-filter=D -- docs/development/incidents.md`で得る。
`git -C <dotfilesの作業ツリー> grep -n -E '^ +再発（[0-9]{4}年' <そのcommit>^ -- 'docs/development/incidents*.md'`で事例の再発行だけを列挙し（書式例の`YYYY`の行は一致しない）、各行が属する事例を原因の単位とする。
新しい行の元の対策が削除前の事例の対策と同じなら、同じ原因として数える。
削除前に記録済みの再発は新しい記録へ書き直さない（`.claude/skills/edit-dotfiles-norms/references/recurrence-record.md`）ため、同じ再発は新旧の片方だけにある。
2回以上再発した事例を分析候補にする。
単発の再発は偶然と区別しにくく、通常は原因を掘る費用に見合わない。
一度の損害が大きいか同条件で続く見込みが高ければ候補に含める。
`agent-basics:bugfix/references/recurrence.md`「対策を選び直す」で維持・修正・撤去を比べる。
効果確認が`insufficient`の採用済みAWIは件数に加えず、各`再発`行が指す是正AWIと元のAWIの対応を確かめる材料にだけ使う（同じ再発を二重に数えないため）。
今回の分析で新たに再発と判定した不具合は、`.claude/skills/edit-dotfiles-norms/references/recurrence-record.md`に従って記録する。

## pyfltr

pyfltrを使った場合は、検索・置換・自動チェックの結果と復旧案内が判断と修正を支援したかを、成功時の表示、警告、エラーも含めて評価する。
個別の操作ミスを一般化せず、CLI自体の改善で同じ失敗を防げる観測事象がある場合だけ候補にする。

## dotfiles配布物

dotfilesまたはその配布物では、原本と配布先、Claude CodeとCodex、POSIXとWindowsの間の同期と、plugin・rules・skills・agents・hooks・settings・生成物の責務を点検する。
規範や通知の分量を不遵守の原因候補にする時は、判断前にdotfiles作業ツリーの`docs/development/audit-records-agent-documents.md`を開く。
参照するのは「.chezmoi-source/dot_claude/docs/session-review-dotfiles.md：dotfiles配布物：2026年11月18日」の比較結果である。
比較が測った成果物と、測っていない長い会話の手順遵守を分ける。
記録を取得できない時は、分量の影響は仮説とする。
読み込み時点に合う参照の配置と、不要な状態・フック・リンクの整理、配布・更新・旧資産の回収・バージョン・生成物の追随を評価する。
規範の反映先は、プロジェクト固有か全エンドユーザー向けかの適用範囲に合わせる。
対象が別リポジトリの場合は、観測事象がdotfilesの配布物に起因すると裏付けられた候補だけをdotfiles向けの提案とし、対象プロジェクトの改善提案と混同しない。
