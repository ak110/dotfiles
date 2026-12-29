# 監査記録: CIの状態とログ

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/coding-standards/references/github-actions.md：検証・依存・CIと公開の設計：2026年12月29日

GitHub.comの[ワークフロー構文](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idstepsparallel)で`parallel`・`background`・`wait`の待ち方と複合アクションの制約を確かめた。
Linuxのactionlint 1.7.12は、次の入力に構文の診断を3件出し、未定義のプロパティは`background`の行に続く`run`だけで検出した。
再検証では`actionlint -version`を確かめ、次の内容を`actionlint -oneline -`の標準入力へ渡して両方の`run`の診断を比べる。

```yaml
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - parallel:
          - run: echo "${{ github.invalid_field }}"
      - id: prep
        background: true
        run: echo "${{ github.invalid_field }}"
      - wait: prep
```

## agent-toolkit/skills/publish-changes/SKILL.md：CI失敗の証拠と対処：2026年10月1日

2026年10月1日、LinuxのGitHub CLI 2.101.0で`ak110/dotfiles`を対象に確認した。
run `36791008397`が進行中でジョブ `110143643856`が`completed/success`のとき、job logs APIを`--allow-escape-sequences`付きで取得すると終了コード0で454行の全ジョブログを保存できた。
保存直後もrunは`in_progress`で、同runとジョブを指定した`gh run view --log-failed`は終了コード1となり、進行中のため取得できない旨を返した。
終了済みの失敗run `36786321272`とジョブ `110128462391`への`gh run view --log-failed`は終了コード0で保存できた。
確認したAPIの成立範囲は進行中runの完了済みジョブである。

再検証では`gh version`と両コマンドのヘルプを取得する。
この節の再検証コマンドでは`<OWNER>/<REPO>`を`ak110/dotfiles`とする。
進行中runに完了ジョブがある場合はrunとジョブの状態をAPIで保存する。
`gh api repos/<OWNER>/<REPO>/actions/jobs/<job ID>/logs --allow-escape-sequences`で全ジョブログを取得する。
同じ対象へ`gh run view <run ID> --repo <OWNER>/<REPO> --job <job ID> --log-failed`を実行し、出力と終了コードを比較する。
取得後もrunが進行中であることを確認し、終了済みの失敗runとジョブにも後者を適用する。
APIは全ジョブログ、`--log-failed`は失敗ステップを返すため、出力件数の一致は求めない。
進行中runがない場合はその条件を未観測とし、新しいCIの起動や事象の発生待ちは行わない。

## agent-toolkit/skills/publish-changes/SKILL.md：CI失敗の証拠と対処：2026年10月24日

2026年10月24日、LinuxのGitHub CLI 2.102.0で`ak110/dotfiles`の終了済み失敗run `39987263957`とジョブ `120529624126`（pytest (3.15)）を対象に確認した。
job logs APIを`--allow-escape-sequences`付きで取得すると終了コード0で29773行・6090534bytesを保存でき、最長行は600188bytes、外側の時間上限による終了の表示を含んだ。
同じrunとジョブへの`gh run view --log-failed`も終了コード0・標準エラー0bytesだったが、17833行・3430008bytesで、テストの進捗44%の行で終わり、時間上限の表示を含まなかった。
APIの原本では、その次の行が600KB前後の試験名を持つ行だった。
GitHub CLIの[該当source](https://github.com/cli/cli/blob/v2.102.0/pkg/cmd/run/view/view.go#L549)は既定の`bufio.Scanner`で行を読み、走査後の`Err()`を返していない。
[`bufio.Scanner`の既定の上限](https://pkg.go.dev/bufio#MaxScanTokenSize)は64KiBである。

再検証では`gh version`を取得し、64KiBを超える行を含む失敗ジョブへ両コマンドを適用して、終了コード・行数・bytes・末尾の行を比較する。
該当する失敗ジョブがない場合は条件を未観測とし、新しいCIの起動や事象の発生待ちは行わない。

## agent-basics/skills/bugfix/references/prevention-and-ci.md：分類：2026年10月7日

2026年10月7日、GitLabのリポジトリ（Runnerはgitlab-runner 18.2.1のDocker executor）のAWI処理回で、許容された終了コード4で終わるはずのジョブがジョブとして終了コード1を報告した事象を再現した。
手段は次のとおりである。
GitLabのジョブ取得とジョブ更新の要求に応える最小のHTTPサーバー（偽のジョブAPI）を、コンテナーから到達できるアドレスで起動した。
`gitlab/gitlab-runner:v18.2.1`の`run-single --executor docker`（ヘルパー `x86_64-v18.2.1`）でジョブを1件ずつ実行し、RunnerがジョブAPIへ送った`exit_code`を報告値として読んだ。
bashのイメージにはCIのジョブと同じダイジェストのPythonイメージ（bash 5.2.37）、shのイメージには`docker:27-cli`を使った。
bashのイメージで外部コマンドが4で終わると、`after_script`の有無にかかわらず1を報告した。
組み込みの`exit 4`は4を報告した。
shのイメージでは外部コマンドの4を4と報告した。
変数`FF_USE_NEW_BASH_EVAL_STRATEGY=true`を与えると、bashのイメージでも外部コマンドの4と5をそのまま報告した。
生成形の典拠はgitlab-runner v18.2.1の`shells/bash.go`の`BashWriter.Finish`で、同フラグが偽なら`: | eval <script>`、真なら`: | (eval <script>)`を生成する。
スクリプトとuvの層だけを含むローカル再現ではこの報告値の差は現れず、Runnerと実行器を含めた再現で初めて直接的原因を対照で確定できた。

再検証では同じ手段で、bashのイメージで`python -c 'import sys; sys.exit(4)'`だけを`script`に持つジョブを、同フラグの指定なしと`true`の2条件で実行し、前者が1、後者が4を報告することを確かめる。
Runnerのバージョンを変えた場合は、そのバージョンの`shells/bash.go`で生成形を確かめてから同じ2条件を実行する。

## agent-basics/skills/bugfix/references/prevention-and-ci.md：シグナルで落ちるプロセスの記録：2026年12月21日

2026年12月21日、Linux 5.15、`core_pattern`が`core`のホストで、Node v26.13.1とgdbを使って観測した。
`ulimit -S -c unlimited`の後に`node --report-on-fatalerror`で起動したプロセスへSIGSEGVを送ると、終了コード139、作業ディレクトリに見かけ588MBのコアが1つ残り、診断レポートは残らなかった。
gdbは全スレッドの呼び出し履歴を出した。

再検証では、空のディレクトリで`node --report-on-fatalerror -e 'process.kill(process.pid,"SIGSEGV");setTimeout(()=>{},1e4)'`を同じ設定で実行し、残るファイルとgdbの出力を確かめる。
