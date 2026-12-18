# 履歴検収コマンドの例

`history-compare`は新旧OID対応を検収し、autosquashでは最終ツリー・件数・制御件名除去・対象外変更保持、amendでは第1親基点の1対1対応と親列を確認する（`--exclude-path`は完全一致指定）。

## autosquashとGitの互換性

検証で使う起動例: `GIT_SEQUENCE_EDITOR=: git -c submodule.recurse=false -c rebase.updateRefs=false rebase -i --autosquash <base>`

`--no-update-refs`はGit 2.38追加で2.34.1では非対応のため、コマンド単位の`-c rebase.updateRefs=false`を使う。

## history-compare: autosquash

```text
atk run-script history-compare -- --operation autosquash --work-dir <worktreeの絶対パス> --old-base <保持した親OID> --old-head <autosquash直前HEAD> --new-base <保持した親OID> --new-head <書換え後HEAD> --output <managed-temp内の対応表JSONの絶対パス>
```

## history-compare: amend

```text
atk run-script history-compare -- --operation amend --work-dir <worktreeの絶対パス> --old-base <保持した第1親OID> --old-head <amend直前HEAD> --new-base <保持した第1親OID> --new-head <amend後HEAD> --output <managed-temp内の対応表JSONの絶対パス>
```

## history-compare: 一部の変更パスを外したrebase

```text
atk run-script history-compare -- --operation rebase --work-dir <worktreeの絶対パス> --old-base <旧base> --old-head <書換え直前HEAD> --new-base <新base> --new-head <書換え後HEAD> --exclude-path <旧OID> <リポジトリ相対パス> --output <managed-temp内の対応表JSONの絶対パス>
```
