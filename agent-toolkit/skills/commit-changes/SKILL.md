---
name: commit-changes
user-invocable: false
description: >
  commitを作る時、作業用ブランチと退避物を扱う時、未commitの差分を破棄する時、
  amend・rebaseなどで履歴を書き換える時に使う。
---

# commitの作成

守る結果: 要求とステージ済み実差分で自担当の保存範囲だけを正確にcommitし、他担当の差分・共有履歴・一時退避物を破壊しない。

## 読む資料と進む先

- 通常commit（競合解消・cherry-pick・revertを含む）は「通常commit」「commitの実行前確認」「commitとフックの検証」へ進む。
- 履歴書換は「履歴の変更と復旧」、未commit破棄と一時ブランチ・退避物整理は「作業用ブランチと退避物の扱い」、push以降は`agent-toolkit:publish-changes/SKILL.md`へ進む（Git操作不能環境ではメッセージ案と確認条件だけを返す）。

## メッセージの書き方

明文方針（`CLAUDE.md`・`AGENTS.md`・`.claude/rules/`・lint設定等、なければ一貫した履歴慣例）に従い、固有方針がなければConventional Commits（`<type>[(<scope>)]: <description>`、本文・trailer前は空行1行）で書く。

- typeと`!`: 配布先主体への影響で`feat`・`fix`・`perf`と内部変更の`chore`・`ci`・`refactor`・`docs`・`test`を使い分ける。
  データ消失・読取失敗・起動失敗を招く移行なし変更（`agent-basics:design-standards/references/data-contracts.md`）にだけ`!`を付ける。
- エージェント向け文書: エージェントの振る舞いを変える判断分岐・規範追加削除は`fix`、振る舞いを変えない構造整理は`refactor`とし、`chore`にはしない。
- 日本語本文は`agent-basics:writing-standards/SKILL.md`に従い、情報漏洩を防ぐため内部認可情報は書かず`WI:`のtrailerだけを添える。

### `Co-Authored-By:`

末尾に`Co-Authored-By: <モデル名> / <推論量> <noreply@...>`を添える。
PreToolUse拒否時は前段未実行、Git hook・`pre-push`拒否時は前段を繰り返さず原因・本文を直して再実行する（検査除外行仕様は`agent-toolkit:commit-changes/references/commit-message.md`参照）。

## Git識別子の扱い

推測転記による誤操作や空refspec削除を防ぐため、`agent-toolkit:commit-changes/references/git-identifier.md`に従い人向けは日付・件名等、工程間は`git rev-parse --short=7 <revision>`（1件ずつ指定）を使う。
外部API等の完全OIDは直前に同環境で終了0・非空・16進桁数を確認して使い、別リポジトリは毎回`git -C <絶対パス>`で指定する。

## 通常commit

1. 安全にレビューとrevertができる単位（計画指定があればそれ、一体適用・一体検証の付帯作業や複数WI横断変更は1 commit可、独立検収可能な作業は分離）を決める。
2. commit権限（メイン、または明示許可・役割`exec`手順がある委譲先）を確認する（`git push`は明示指示がない限り委譲元が担う）。
3. 本書「commitの実行前確認」を済ませ、WI実装commitには`Co-Authored-By:`と同段落に空行なしで`WI: <WIファイル名>`を添えて「hookの打ち切りと退避の復元」の形でcommitし（中断一時commitは統合前にまとめ直す）、完了後に「commitとフックの検証」を確認する。

## commitの実行前確認

1. `git status`表示だけに頼って他担当差分を混入させる害を防ぐため、`git diff --cached`の実差分で自担当変更の過不足を確認し、他担当の未commit差分はステージせず残す。
2. 作業ツリーやindexを戻すときはパス限定（`git restore <パス>`等）を基本とし、全体操作は他担当差分を壊さないと確かめたときだけ行い、ベースcommit変化時は影響差分だけを確認して続行する。
3. `agent-basics:check-execution/SKILL.md`に従い必要検査（CI関門明記プロジェクトのCI無条件検査は省略可）と競合解消後のマーカー不在（`git grep -nE '^(<{7}|={7}|>{7})( |$)' -- .`）を確かめる。
4. 解除条件付き暫定対応を含む場合は保存済みAWIに正式対応・解除条件・期待結果・期限があることを確かめる。
5. 検査漏れを防ぐため`--no-verify`・`-n`・`SKIP`等でhookを迂回せず、pre-commit退避競合かつ対象検証済みまたはプロジェクト明示許可時だけ例外適用して理由を報告する。

### hookの打ち切りと退避の復元

1. POSIXホストのhook付きcommitは`atk run-script commit-with-timeout -- -C <絶対パス> --timeout <秒> -- <git commit引数>`（`commit`語は省略）で実行する。
   猶予150秒込みでホスト上限未満（Claude Code背景は7,200,000ms以下・前景は600,000ms未満）とし、Windowsは対象外とする。
2. prekの未ステージ退避消失を防ぐためSIGTERM・SIGKILLで強制終了せず（`commit-with-timeout`はSIGINT送信と最大120秒の復元猶予・残存回収を行う）、打ち切り後は原因と退避復元を確かめてからやり直す。
3. 失敗・中断出力に`Unstaged changes detected. Temporarily saving them to <パス>`があるときは、prek終了後に退避復元を確かめる。
   `git diff --binary --src-prefix=a/ --dst-prefix=b/`と`~/.cache/prek/patches/`（または`PREK_HOME`）の退避本文を比べる。
   未復元なら`git apply <退避ファイル>`で戻し、一致確認後に退避ファイルを消す。

## commitとフックの検証

二重実行を避けつつ検査漏れを防ぐため、フック保存出力で計画検証を代替するのは`pyfltr list-runs`・`show-run`等で各ツールの名前・対象ファイル・終了0が計画分を覆うと確かめたときだけに限定し（集約表示だけで代用せず不足ツールは別実行）、フックによるファイル更新後は影響結果を取り直す。

## 作業用ブランチと退避物の扱い

守る結果: 自作成の一時ブランチ・退避物を区切りで確実に回収しつつ、所有者不明や他担当利用中の差分を誤削除しない。

保護が必要な所有者稼働不明の差分だけを退避し、不要明示または未利用確定の作業物は退避を残さず消す（過去の退避物は`agent-toolkit:run-commands/SKILL.md`「プロセス終了の安全規定」で由来と要否を調べ、private-notesでは退避も破棄もしない）。

1. 他worktreeとの混線を防ぐため共有`git stash`は新設せず、旧基点一時commit・旧worktree保持・認可済み`atk worktree-stash`（merge進行中は次小節）を使い、採用分の移行確認まで旧差分を保つ。
2. 消去前は不要確定分を除き統合先反映を種類別に確かめる。
   - 一時ブランチ: `git cherry -v`・`git diff --diff-filter=A`・必要に応じ`git diff <対象> <統合先> -- <files>`で確認する。
   - `git stash`・`refs/worktree/<ラベル>`: `git stash show --include-untracked -p <識別子>`確認後に`atk worktree-stash drop '<識別子>'`で消す。
   - 別パス複製・hook退避ファイル: `diff`または復元一致確認後に消す（不一致時は保持報告）。
   - origin作業ブランチ: session ID含有名で`予定`と`作成済み: <branch> <OID>`を引き継ぎ記録へ残し、記録OID一致かつPR headや他基点でないrefだけを`--force-with-lease=refs/heads/<branch>:<OID>`で消す。

### merge進行中の退避

`git stash pop`で競合解消状態とmerge文脈が失われる害を防ぐため、`git merge`進行中は`git stash`を使わず別パス`cp`か別ブランチ作成で退避し、完了後に回収する。

## 履歴の変更と復旧

### プッシュ済み判定

共有履歴破壊を防ぐため、`git log --decorate`ではなく`git fetch --all --prune`成功後の`git for-each-ref --contains=<対象sha> refs/remotes/`で判定する（失敗は判定不能）。
   共有履歴破壊を防ぐためamend・fixupはpush前commit（または`agent-toolkit:publish-changes/SKILL.md`「原因commitへ取り込む区分」3条件充足時）だけに限定し、公開済みcommitは新規commitで修正する。

### 修正方法の選択

1. 同一単位の変更は既存commitへ統合し（レビュー修正は専用commitを作らず、単独成立・検証可能な過去commitへのfixupか不能時は計画最新commitへ統合し、push済みなら共有履歴保護を優先して新規commitにする）、OID不一致時は変更せず確認する。
2. 操作前後の確認手順1〜3を済ませ、直前1件のみは再判定後に`git commit --amend --no-edit`で統合する。
   過去を含む場合は履歴順に`--fixup=<sha>`（メッセージ変更は`--fixup=amend:<sha>`か`--fixup=reword:<sha>`）を作ってからautosquashを1回だけ実行する。
   再開時は`fixup!`等の残存確認後に実行し、通常commitへの組直し時は差分・件名・本文を1対1照合する。

### 操作前後の確認

1. サブモジュール汚染を防ぐため親リポジトリ操作には毎回`git -c submodule.recurse=false`を付けて前後一致を確認する。
2. hook競合を防ぐため事前に正式formatter差分まで含めて対象差分だけをステージし（未ステージ残存なしを確認、マージamend前は`git write-tree`の完全OIDを保持）、単独`git log`等で統合先を確定する。
3. autosquash・amend直後は`agent-toolkit:commit-changes/references/history-rewrite.md`の`history-compare`を実行して終了0を確認する。
   併せて中間検証や最終メッセージ（`WI:`保持）と`git show HEAD:<path>`を確かめる。

### fixupの実行上の制約

1. 作成前とautosquash直前に`refs/heads`一覧を控え、`<最古fixup対象>^..<元HEAD>`にmerge・push済み・制御語開始commitがなく件名が一意であることを確かめる。
   通常fixupの件名重複時のみ`fixup! <対象の完全OID>`を使え、`amend:`/`reword:`の重複や異常時は中止する。
2. 非対話の`--fixup`では1行目を保つ`GIT_EDITOR`と`--no-verbose`を使って既存trailerを保ち、直後に`git log -1 --format=%s`の一致を確認する。
3. Git 2.34.1互換と他ブランチ参照保護のため`--no-update-refs`は使わない。
   `GIT_SEQUENCE_EDITOR=: git -c submodule.recurse=false -c rebase.updateRefs=false rebase -i --autosquash <base>`で実行する。

### 失敗時の扱い

`agent-toolkit:exec-review/references/review-fix.md`のphase区分に従い、公開履歴と成果を保てる認可内失敗（formatter差分未ステージ等）は復旧再試行する。
マージ期待ツリー欠落・`updateRefs`による他ブランチ移動・担当外競合・帰属不明差分は触らず、`git status --short`と`git log --oneline -5`を添えて委譲元へ返す。

### 一部の変更パスを外した対応の確認

件数を保って一部パスだけ外したrebaseでは`--exclude-path <旧OID> <相対パス>`（競合解消併用時は`--resolved-conflict`も）で`history-compare`対応表を作る（commit削除や分割には使わない）。

### 履歴確認の起動形

出力肥大を防ぐため基準OID保持時は`git log --oneline --decorate <基準OID>^..HEAD`（autosquash前後等は最古fixup対象基準）、未保持時は`git log --oneline --decorate -n 20`を使う。

### 書換え後の再検証

OID対応だけで旧検証を流用せず新HEADで影響検証を取り直し、`git log -1 --format=%B`で末尾`WI:`行の保持を確認する。

### 履歴変更の報告

操作種別・新旧HEAD・`history-compare`終了コードと対応表所在・WI対応記録（失敗時は操作名・終了コード・状態出力）を返す。

## 返す報告に含める項目

作成commitの短縮OIDと件名、迂回したhookと理由、保持した退避物と理由、続行できない理由を返す。
