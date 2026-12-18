# コミットメッセージ検査の仕様

検査対象からは既定の`#`または明示`core.commentChar`のコメント行が除かれるため、`--cleanup=verbatim`や`core.commentChar=auto`で`#`開始行が本文へ残る場合の単独違反は検出されない。
