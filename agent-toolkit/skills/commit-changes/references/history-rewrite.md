# 履歴検収コマンドの例

履歴書き換え後は`history-compare`で新旧OID対応と対象外差分の保持を確認する。

## autosquashとGitの互換性

検証で使う起動例: `GIT_SEQUENCE_EDITOR=: git -c submodule.recurse=false -c rebase.updateRefs=false rebase -i --autosquash <base>`

## history-compareの実行例

```text
atk run-script history-compare -- --operation autosquash --work-dir <worktree絶対パス> --old-base <親OID> --old-head <書換え前HEAD> --new-base <新親OID> --new-head <書換え後HEAD> --output <対応表JSONの絶対パス>
```

一部パスのみ除外したrebaseでは`--exclude-path <旧OID> <相対パス>`を添える（詳細は`--help`）。
