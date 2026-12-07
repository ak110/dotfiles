# HEADの比較コマンド

比較には前回のレビューHEAD `R`、最新のHEAD `H`、開始時のHEAD（rebaseした場合はrebase先のOID）`<基点>`を使う。

| 出力 | コマンド |
| --- | --- |
| WIの判定対象commitの候補 | `git log --grep "WI: <ファイル名>"` |
| commitの変更ファイル | `git show --name-only --format= <commit>` |
| 判定対象commitの対応（`=` は同一） | `git range-diff <開始時のHEAD>..<R> <基点>..<H>` |
| レビューHEAD以降の変更ファイル | `git diff --name-only <R> <H>` |
| 統合先を取り込んだmerge commitの解消内容（空なら自動のmerge） | `git show --remerge-diff --format= <merge commit>` |
