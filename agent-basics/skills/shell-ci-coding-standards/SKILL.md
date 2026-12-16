---
name: shell-ci-coding-standards
user-invocable: false
description: >
  Bash、PowerShell（`.ps1`）、Windowsバッチ（`.cmd`・`.bat`）、Dockerfile、GitHub Actions、
  GitLab CI（`.gitlab-ci.yml`・私設GitLabへの`glab`照会）のスクリプトや設定を書く・直す・確認・レビューする時に使う。
---

# シェル・CI・Dockerfileのコード基準

Bash・PowerShell・Windowsバッチ・Dockerfile・GitHub Actions・GitLab CIのスクリプトと設定を書く・直す・レビューし、実行環境差による破損やCI・コンテナーの不具合を防ぐ。
共通の実装基準・ファイル編集・文字の扱いは`agent-basics:coding-standards`を参照する。

## 対象別の参照資料

| 対象 | 読む時点 | 参照資料 |
| --- | --- | --- |
| Bash | Bashのスクリプトを書く・直す時（外部入力を扱う処理や削除を含む） | `agent-basics:shell-ci-coding-standards/references/bash.md` |
| PowerShell | `.ps1`などを書く・直す時、改行・BOMを決める時、COMを操作する時 | `agent-basics:shell-ci-coding-standards/references/powershell.md` |
| Windowsバッチ | Windowsで動くスクリプトの方式（PowerShellかバッチか）を選ぶ時と、`.cmd`・`.bat`を書く・直す時 | `agent-basics:shell-ci-coding-standards/references/windows-batch.md` |
| Dockerfile | Dockerfileとコンテナーの実行設定を書く・直す時 | `agent-basics:shell-ci-coding-standards/references/dockerfiles.md` |
| GitHub Actions | GitHub Actionsのworkflowを書く・直す時と、CI・公開の構成を決める時 | `agent-basics:shell-ci-coding-standards/references/github-actions.md` |
| GitLab CI | `.gitlab-ci.yml`を書く・直す・検証する時と、私設GitLabへの`glab`の照会がTLS検証エラーになった時 | `agent-basics:shell-ci-coding-standards/references/gitlab-ci.md` |
