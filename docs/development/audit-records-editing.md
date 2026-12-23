# 監査記録: ファイル編集

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/coding-standards/SKILL.md：ファイル更新時の編集ツールの前提：2026年10月7日

2026年10月7日、Claude Code 2.1.292で、Bashのリダイレクトや`cp`で作ったファイル、変数を含むパスや複数コマンドの連結で表示したファイルへの`Edit`と、未読の既存ファイルへの`Write`は、`File has not been read yet.`で拒否された。
単独の`cat <絶対パス>`の後は成功したが、どのBashの読み取りが既読として扱われるかは公開されていないため、条文は`Read`を先に行うことだけを定める。
再検証は、取得手段ごとに`Edit`と`Write`を発行し、拒否の有無と`Read`の後の成否を比べる。
