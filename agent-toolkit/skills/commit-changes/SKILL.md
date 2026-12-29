---
name: commit-changes
user-invocable: false
description: >
  コミットを作る時、作業用ブランチと退避物を扱う時、未コミットの差分を破棄する時、
  amend・リベースなどで履歴を書き換える時に使う。
---

# コミットの作成

## 目的

自担当の変更範囲だけを適切な粒度と規約どおりのメッセージでコミットし、他担当の未コミット差分・共有Git履歴・一時退避物を破壊しない。

## 主な手順

1. **メッセージと識別子**: 固有規約がなければConventional Commits（規範判断を変える改訂は`fix`、整理は`refactor`）で書き、`Co-Authored-By:`と`WI: <ファイル名>`を添える。
2. **実行前確認**: `git diff --cached`でステージ実差分を確認して他担当の差分を混ぜず、競合マーカーが残っていないことと必要なチェックの通過を確かめ、`--no-verify`でフックを迂回しない。

### 読み手ごとの識別子

- 人間向けの報告・文書では`agent-basics:writing-standards/SKILL.md`「文章の共通規定」に従い、ブランチ名も添える。
  手元のWI名は、採用の記録に使うコミットの`WI:`行を除き、非公開の報告・文書と計画・WI・レビュー指摘管理表に限って併記する。
- エージェントや工程間の受け渡しでは`git rev-parse --short=7 <revision>`（1件ずつ指定）の7文字以上の短縮OIDまたは直前に解決した完全OIDを使う。

### フックの打ち切りと退避の復元

POSIX環境で時間のかかるフック付きコミットを実行する時は`atk run-script commit-with-timeout`を使う。
`SIGKILL`等でprekの未ステージ退避パッチ（`~/.cache/prek/patches/`）を失わないよう注意し、中断時は復元を確かめて再実行する。
作業ツリーを共有して複数の担当が動く場合は、コミットの退避から復元までと他の担当の編集・試験・コミットの時間を分け、並行する時は作業ツリーを分ける。

## 注意点

### 作業用ブランチと退避物の扱い

- 全worktreeで共有される`git stash`は混線防止のため新設せず、一時コミット・隔離worktree・`atk worktree-stash`（`git merge`進行中は別パス複製）を使う。
  退避用に独自の名前のローカルブランチは作らず、一時領域に退避して同じ作業で消す。
  後任へ残す場合は`atk trial-worktree create <managed-temp内の未存在の絶対パス> --branch --hold`を使い、所有者と消費者の終了確認から7日後の掃引で変更を30日間の控えに移す。
- 一時ブランチや退避物を消す前は統合先への反映を`git cherry -v`や`diff`で確かめる。

### 取り消せないプッシュ

`git push`の送信元が空のrefspecはリモートの参照を消すため、変数を展開する時は空でないことを先に確かめる。
リモートの一時ブランチの削除は、必ず期待OID付きの`--force-with-lease`で行う。

### 操作前後の確認

`amend`や`autosquash`は`git fetch`後に未プッシュと確認できた自ブランチコミット（または`publish-changes`の3条件充足時）だけに限定する。
親リポジトリ操作には`git -c submodule.recurse=false`を付ける。
書き換え後は、行った操作に合わせて、対象外の変更が失われていないことを確かめ、最後に検証を通したツリーと内容が違う時だけ再検証を通す。

- 直前の1コミットの`amend`: `git diff <書換え前HEAD> HEAD`が、加えた修正だけを示すことを見る。
- `autosquash`とリベース: 次のコマンドで新旧の対応も確かめる（リベースの後は`--operation rebase`に替える。一部のパスだけを除いたリベースなどの引数は`--help`）。

```text
atk run-script history-compare -- --operation autosquash --work-dir <worktree絶対パス> --old-base <親OID> --old-head <書換え前HEAD> --new-base <新親OID> --new-head <書換え後HEAD> --output <対応表JSONの絶対パス>
```

### fixupの実行上の制約

他ブランチを動かさないため、`GIT_SEQUENCE_EDITOR=: git -c submodule.recurse=false -c rebase.updateRefs=false rebase -i --autosquash <base>`で実行する。

### 失敗時の扱い

コミットやリベースがフックや競合で失敗した時は、`--no-verify`で迂回せず失敗原因を解消し、ステージ差分と退避物の整合を確かめてから再実行する。
