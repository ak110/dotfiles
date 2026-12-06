# 分岐条件の効果の裏付け

一時的なコード置換で分岐条件の効果を確かめる時に、既存の変更とサブモジュールを壊さずに元へ戻すための手順である。

方法の基準はtesting-standardsの「分岐条件の効果の裏付け」にある。
一時的なコード置換は、確かめるHEADから作った隔離の作業ツリー（`agent-toolkit:run-commands/references/managed-temp.md`「試行用worktree」）で行うことを既定とする。
同じ作業ツリーで行うのは、未commitの変更が自分の所有で他の担当と共有しておらず、変更の認可がある時に限る。
その場合は、置換の前にインデックスと作業ツリーの差分を、`git diff --cached`と`git diff`に`--binary --src-prefix=a/ --dst-prefix=b/`を付けて自分の一時領域へ保存する。
接頭辞を指定するのは、`diff.noprefix`などの設定で保存した差分を`git apply`が適用できなくなるためである。
`git stash`の一覧は他のworktreeやセッションと共有されるため使わない。
確認の後に`git -c submodule.recurse=false restore --source=HEAD --staged --worktree <パス>`でインデックスと作業ツリーの両方を戻す。
保存した差分は、インデックスの分を`git apply --index`、作業ツリーの分を`git apply`の順に適用して元の状態へ戻す。
親リポジトリだけを戻し、初期化済みサブモジュールのHEAD、ブランチ、作業内容は保つ。
