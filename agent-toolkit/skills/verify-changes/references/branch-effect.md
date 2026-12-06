# 分岐条件の効果の裏付け

一時的なコード置換で分岐条件の効果を確かめる時に、既存の変更とサブモジュールを壊さずに元へ戻すための手順である。

方法の基準はtesting-standardsの「分岐条件の効果の裏付け」にある。
一時的なコード置換で確かめる場合は、置換の前に既存の未commitの変更を一時的なcommitで退避する（`git stash`の一覧は他のworktreeやセッションと共有されるため使わない）。
確認の後に`git -c submodule.recurse=false restore --source=HEAD --staged --worktree <パス>`でインデックスと作業ツリーの両方を戻す。
退避のcommitを作った場合は、戻した後に`git reset HEAD~1`で解いて未commitの変更へ戻す。
親リポジトリだけを戻し、初期化済みサブモジュールのHEAD、ブランチ、作業内容は保つ。
