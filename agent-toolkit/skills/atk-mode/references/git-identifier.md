# Git識別子の扱い

報告で対象を識別する値と、コマンドへ渡す値は用途が違う。
いずれも実行結果から取り、記憶や推測で組み立てない（`agent-basics:writing-standards/references/quality-principles-facts.md`）。

## 読み手ごとの識別子

| 使う人・場面 | 渡すもの |
| --- | --- |
| 人が変更を見分ける報告・記録・成果物 | 日付と件名、ブランチ・タグ、PR・MR番号、ログURL、計画・WI名、レーン識別子など。commitを示す時は`agent-basics:writing-standards/references/writing.md`「文章の共通規定」に従う |
| エージェントがcommitを再取得する記録・工程間の受け渡し | `git rev-parse --short=7 <revision>`による7文字以上の一意な短縮OID。完全なOIDは次節で操作時に解決する |

`--short`だけだと最小長が`core.abbrev`に依存する。
`git rev-parse --short=7`へは1回に1件のrevisionを渡す（複数では`fatal: Needed a single revision`）。
peel式は丸ごと1引数にし、PowerShellでは`git rev-parse --verify 'HEAD^{commit}'`のように単引用符で囲む。

## 完全なOIDの解決

外部のコマンドやAPIが40桁か64桁の完全なOIDを求める場合は、操作の直前に同じ実行環境で`$(git rev-parse <revision>)`のように解決して変数へ入れる。
終了コードが0で、値が空でなく、形式が正しいことを確かめてから、その操作にだけ使う。
会話の履歴や古い出力から書き写した値は使わない。
コマンド置換が失敗して空文字列が渡ると操作の意味が変わり、とくに`git push`のrefspecでは、送信元が空になるとリモート参照の削除になる。

## 別のリポジトリの操作

現在の作業ディレクトリと異なるリポジトリを操作するGitコマンドは、`git -C <解決済みの絶対パス>`で対象を各コマンドへ明示し、`cd`の移動を後続のコマンドへ引き継がない。
