# 一次回収から漏れた資源の回収

守る結果: 利用中または公開検収前の資源を破壊せずに、一次回収から漏れたレーン・試行worktree・作業branchを確実に片付ける。

- `atk lane delete --list`で作成会話によらず全割当登録を一覧する。
  終了した作成者の試行および引き継ぎ記録で作成済みかつ`agent-toolkit:commit-changes/SKILL.md`「作業用ブランチと退避物の扱い」を満たすorigin作業branchだけを回収対象とする。
  `agent-toolkit:run-commands/SKILL.md`「試行用worktree」。
  予定のみ・所有や用途不明のrefは誤削除を防ぐため保持して報告する。
- 残存資源を利用中・回収可能・判定不能に分けて件数と最古経過時間を確認し、通知や棚卸しだけで済ませず回収可能分を実際に回収する。
- 統合済み・公開検収前の割当は証跡喪失を防ぐため`agent-toolkit:process-wi/SKILL.md`「送信後の早期回収」だけを適用して強制回収やリース変更で保持を解かない。
  検収後・採否確定後に`atk lane delete --record <所有登録>`で回収する。
  延期adoptのみ残る割当は観測担当記録後に回収する。
- 未統合の割当は再開するなら同一識別子の`atk lane create`で引き継ぎ、再開しないなら判定根拠をWI本文へ残して`atk lane delete --lane <割当識別子> --repo <統合先worktree> --discard`で回収する。
  誤検出や破損登録で止まった場合だけ非稼働確認後に`--force`を使い不具合をAWI化し、リースずれは先に`atk wi return-to-inbox <WI> --force-lease <理由>`で解く。
- 稼働中作業の破壊を防ぐため、稼働中・別用途・所有や利用状態が判定不能な資源は名前や経過時間だけで消さず保持する。
