# 一次回収から漏れた資源の回収

process-loopのオーケストレーターが、一次回収から漏れた資源を回収の判定と同じ入口から見つけ、利用中の資源を消さずに残りを放置しないための手順である。

- `lane delete --list`には、作った会話に依らずすべての割当の登録が載る。
- レーンの回収は、終了した作成者の試行（`agent-toolkit:run-commands/SKILL.md`「試行用worktree」）も扱う。
  originの作業branchは、担当の引き継ぎ記録（`agents start`が返す`handoff_record_path`）の予定の行で候補を見つけ、作成済みの行と`agent-toolkit:commit-changes`「作業用ブランチと退避物の扱い」の確認を満たすものだけを消す。
  予定だけ・所有か用途の不明なrefは保持して報告する。
- 残りを利用中・回収可能・判定不能に分け、件数と最古の経過時間で確かめ、回収可能な残りを放置しない。
  通知や棚卸しを回収の代わりにしない。
- 統合済みで公開の検収前なら`agent-toolkit:process-wi/SKILL.md`「送信後の早期回収」だけを使い、検収後も対象を指定して`atk lane delete --record <所有登録>`で回収する。
  公開検収前の保持を、以下の強制回収やリースの変更で解除しない。
  検収後も採否の確定まで保持し、延期adoptだけ残る割当は`process-wi`の手順で観測担当を記録して回収する。
  未統合の割当は、再開するなら同じ割当識別子で`lane create`して成果を引き継ぎ、再開しないなら`lane delete --lane <割当識別子> --repo <統合先worktree> --discard`で回収する。
  残すか捨てるかの判定と根拠は割当のWIの本文へ記録する。
  誤検出や破損登録で止まれば、非稼働を確かめ`lane delete --force`を`--lane`か`--record`で実行し、不具合をAWIにする。
  リースずれは先に`atk wi return-to-inbox <WI> --force-lease <理由>`で解く。
- 稼働中、別の用途、所有や利用を判定できない資源は消さず、名前や経過時間だけで回収しない。
