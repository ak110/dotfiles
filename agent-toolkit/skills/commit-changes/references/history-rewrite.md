# 履歴検収コマンドの例

`history-compare`のJSONは新旧OIDの対応を示す。
autosquashでは最終ツリー・件数・制御用件名の除去・fixup対象以外の変更保持を検収する。
amendでは第1親を基点とした旧新1件ずつの対応と、順序込みの親の列を確認する。
`--exclude-path`はパターンではなく変更パスとの完全一致である。

## autosquashとGitの互換性

検証で使う起動例: `GIT_SEQUENCE_EDITOR=: git -c submodule.recurse=false -c rebase.updateRefs=false rebase -i --autosquash <base>`

`--no-update-refs`はGit 2.38で追加され、2.34.1では認識されない。
2.38より前のGitには参照を自動更新する機能がない。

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
