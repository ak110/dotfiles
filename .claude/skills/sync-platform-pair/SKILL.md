---
name: sync-platform-pair
user-invocable: false
description: >
  LinuxとWindowsのペアファイル（`.sh`と`.cmd`、拡張子なしの`bin/<name>`と`bin/<name>.cmd`、`.sh`と`.ps1`、
  `.sh.tmpl`と`-windows.ps1.tmpl`、`*.posix.json`と`*.win32.json`など）を編集するときに使う。
---

# Linux/Windowsペアファイルの編集支援

守る結果: Linux向けとWindows向けのペアファイルの振る舞いを一致させ、片方のOSだけが古い挙動のまま取り残される不具合を防ぐ。

片方のOS向けのファイルを変更する担当は、frontmatterのファイル名規則で対応するもう一方を特定してから着手する。
両方で同じ結果に届くよう実装し、実行できるOSと構文だけを確かめたOSの結果を分ける。

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| PowerShell（`.ps1`・`.ps1.tmpl`）側を編集する前 | `agent-basics:coding-standards/references/powershell.md` |
| Bash（`.sh`・`.sh.tmpl`）側を編集する前 | `agent-basics:coding-standards/references/bash.md` |

## 両方へ反映する

1. 実質的な処理の変更は両方のファイルへ入れ、差はプラットフォーム固有の記法と作法だけにとどめる。
   LinuxとWindowsで分岐するコードのテストの書き方は`agent-basics:testing-standards/SKILL.md`「プラットフォーム分岐の検証」に従う。
2. 新しいペアを作るときは両方のOS向けのファイルを同時に足す。
   ファイルの種類によっては、OSごとの配布を制御するため`.chezmoiignore`へ除外の設定を足す。
3. PowerShell側でBOMなしUTF-8のテキストを出すときは`System.Text.UTF8Encoding`のインスタンスを使う（`install-claude.ps1`の`$script:utf8NoBom`）。
4. `.sh.tmpl`の`set`のオプションは`.chezmoi-source/run_after_post-apply.sh.tmpl`の書き方に合わせる。

## OS別に確かめる

実行できる側は実際に動かし、直接実行できない側は構文を確かめる。
両方のパスを`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」の対象を限定した起動の形に渡す。
Windowsの実OS固有の動作と、ローカルの`make test`が実行しないCIジョブは、`.claude/skills/develop-dotfiles/references/verification-publishing.md`「push前のチェックとCIだけが実行するチェック」で確かめる。
