# dotfiles環境の振り返り観点

守る結果: 実際の観測から律速区間・再発要因・配布物の不整合を特定し、後続のdotfiles運用の所要時間と品質を改善する。

`/atk-mode review-session`でdotfilesを分析するメインが使い、所在は`atk run-script session-review-prepare`のJSONの`reference_document`から取得する。

## セッションの所要時間目標

`github.com/ak110/dotfiles`を処理対象に含む`agent-toolkit:atk-mode`の作業`process-wi`セッション（別ディレクトリ起動のオーケストレーターを含む）へ適用する。
それ以外の作業は無関係な基準の誤適用を防ぐため目標値の対象から外し、通常の品質・費用比較で評価する。

- 所要時間はWIごとに選定（取り込み）からそのWIを含む公開の反映検収まで（公開・CI・ユーザー再開待ちを含む）を数える。
  作業外の空き時間の混入を防ぐため取り込み前と反映検収後の待機・振り返りは含めず、内訳分析は`agent-toolkit:review-session/references/cost.md`「所要時間の分析と改善」に従う。
- 処理したAWIの件数によらず、WIの取り込みから反映検収まで3時間以内を目標とする。
  選定の完了条件は`.claude/skills/develop-dotfiles/SKILL.md`「所要時間と完了条件」に従う。

起動方法と目標超過の有無によらず、WIごとの内訳から品質を保った高速化を検討する。

- 目標内なら記録の照会結果から提案の要否を判断し、超過時は`agent-basics:bugfix/references/prevention-and-ci.md`「害と費用の比べ方」で律速区間への再発防止策（手戻り等の品質問題を含む）を確定する。
- 適切に並列化されていれば処理件数が所要時間へ与える影響は小さいため、構造欠陥の見逃しを防ぐべく件数増加を超過の許容理由にしない。
  並列化の成立条件と律速区間を調べ、過去対策との比較は`agent-toolkit:review-session/SKILL.md`「原因と対策」に従う。

## 再発の集計

batch分析の対象にdotfiles作業が含まれる場面で、機能していない対策を見直すため再発記録を原因単位で数える。

- 2026年11月22日以降は`git -C <dotfilesの作業ツリー> log -E --grep='^再発: ' --format='%h%n%b'`で列挙し、元の対策commitを原因単位とする。
- それ以前は`git -C <dotfilesの作業ツリー> log -1 --format=%H --diff-filter=D -- docs/development/incidents.md`の親コミットを起点にする。
  その親から`git -C <dotfilesの作業ツリー> grep -n -E '^ +再発（[0-9]{4}年' <そのcommit>^ -- 'docs/development/incidents*.md'`で列挙し、属する事例（同対策なら統合）を原因単位とする。
- 二重計上を防ぐため削除前記録済みの再発は新形式へ書き直さず、効果確認が`insufficient`の採用済みAWIも件数には加えず是正AWIと元AWIの対応確認だけに使う。
- 偶然の単発事象への過剰投資を防ぐため2回以上の再発（または単発でも損害大・同条件継続見込み高の事例）を候補とし、`agent-basics:bugfix/SKILL.md`「対策を選び直す」で維持・修正・撤去を比べる。
- 新たに再発と判定した不具合は`.claude/skills/edit-dotfiles-norms/references/recurrence-record.md`に従って記録する。

## pyfltr

pyfltrを使った場面では、検索・置換・自動チェックの出力と復旧案内が判断と修正を助けたかを成功時・警告・エラーを含めて評価する。
過剰な仕組み追加を防ぐため個別の操作ミスを一般化せず、CLI自体の改善で同種失敗を防げる観測事象がある場面だけ改善候補にする。

## dotfiles配布物

原本と配布先、Claude CodeとCodex、POSIXとWindowsの同期、およびplugin・rules・skills・agents・hooks・settings・生成物の責務と読込時機を点検する。

- 規範や通知の分量を不遵守の原因候補にするときは、根拠のない削除を防ぐため`docs/development/audit-records-agent-documents.md`を開く。
  「.chezmoi-source/dot_claude/docs/session-review-dotfiles.md：dotfiles配布物：2026年11月18日」で測定範囲と未測定範囲を分け、未取得時は仮説とする。
- 不要な状態・フック・リンクの整理と旧資産回収・版・生成物の追随を評価し、規範の反映先は適用範囲（プロジェクト固有か全ユーザー向けか）に合わせる。
- 対象が別リポジトリのときは責務混同を防ぐためdotfiles配布物に起因する証拠がある候補だけをdotfiles向けとし、対象固有の改善は対象プロジェクト宛てに分ける。
