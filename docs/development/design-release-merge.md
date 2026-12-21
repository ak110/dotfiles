# rulesetとマージ後の同期の設計記録

[設計記録の索引](design.md)

## rulesetの更新手順

ruleset `21524717`のrequired checkは共通8名と`statusline-version`の9件とし、`statusline-version`以外は共通CIのjob表示名と一致させる。
ruleset更新前の個別GETでは、応答の完全IDが`21524717`、`source`が`ak110/dotfiles`、`target`が`branch`であり、条件が`refs/heads/master`を対象とすることを確認する。
確認した完全IDは、送信前後の個別GETとPUTのURLパス`repos/ak110/dotfiles/rulesets/21524717`へ固定する。
ruleset更新の本文はmanaged-tempの中のJSONファイルへ保存し、送信前に保存したJSONファイルを読み戻す。
トップレベルキーが`name`、`target`、`enforcement`、`bypass_actors`、`conditions`、`rules`のいずれかであり、`id`を含まないこと、`refs/heads/master`条件、9件のrequired check名を検証する。
検証に成功した同じファイルを`gh api --method PUT --input <検証したJSONファイルの絶対パス> repos/ak110/dotfiles/rulesets/21524717`へ渡す。
擬似端末の標準入力を更新本文の搬送に使わない。
更新要求が失敗した場合は、追加のPUTを実行する前に対象rulesetを個別GETで再取得する。
再取得した現行状態が更新前状態と完全に一致し、送信するJSONファイルの内容が検証時から変化しておらず、失敗の原因が本文の搬送であって送信方法をファイル入力へ是正できることを確認できる場合だけ、同じ本文の再送を1回だけ許可する。
現行状態を取得できない場合、現行状態が更新前状態と一致しない場合、更新後の確認が期待値と一致しない場合は再送せず、更新前状態と現行状態を保持して続行できない理由を返して終了する。
更新本文を擬似端末の標準入力へ渡す案は、本文が欠落した場合に更新未成立と適用結果不確定を区別できないため採用しない。
すべての更新失敗を状態不明として一律に再送禁止とする案も、更新が成立していないことを再取得で確定できる場合まで工程を停止させるため採用しない。

ruleset一覧には個別ref条件が含まれないため、同名候補の完全なIDを取得した後に個別GETで対象repository、branch rulesetおよび`refs/heads/master`を確認する。
候補が0件の場合は作成し、1件の場合は完全IDへPUTする。
複数件、取得失敗または対象不一致の場合は設定を変更しない。
`required_linear_history`はマージコミット要件と両立しないため設定しない。

GitHubのruleset API仕様は、2026年8月26日時点の[Rulesets REST API](https://docs.github.com/en/rest/repos/rules?apiVersion=2026-03-10)を参照する。

workflowの`workflow_run`入力境界は同日時点の[workflow_runイベント仕様](https://docs.github.com/actions/using-workflows/events-that-trigger-workflows#workflow_run)を参照する。

## マージ後の取り込みと検収

PRマージ後は、`origin/master`をマージコミットの基準として保持する。
`master`へは`master`を祖先に含むrelease branchだけをマージするため、マージコミットのツリーはマージ前に必須checkの成功を確認したPR headのツリーと同じになる。
マージ後のmaster pushのCIはrelease branchのpush runを再利用し、同じ中身の再実行を待たない。
atk-launcherとstatusLineのReleaseは、release branchのCIの成功を契機にマージより前に公開され、マージ前に`scripts/release_dotfiles.py release-assets`で公開済みを確かめる。
`master`へのpushではReleaseを作り直さない。
atk-launcherはマージ前の`release-assets`だけで確かめ、statuslineはマージ後にもタグ・GitHub Release・2成果物を省略せずに検収する。

採番のcommitは`atk lane merge-release`が統合先の排他の中で`develop`へmergeする。
以前は`origin/master:refs/heads/develop`を直接pushして`develop`を`master`へ揃えていたが、リリース中も統合を続けると手元の統合先と`origin/develop`が分岐するため撤去した（2026年12月4日）。
取り込みは統合先の作業ツリーがcleanで中断状態のないときだけ行い、公開済み上流に遅れていれば排他の中でfast-forwardする。
未公開の変更があれば受け付けず、競合したらリリースのmergeだけを中止する。
ただし委譲元が同じpushに含めてよいと認めた未pushの統合は、統合先HEADの完全OIDを`--accepted-head`で渡し、HEADが一致して上流がその祖先のときだけ受理する。
上流が祖先なら無条件に受理する形は、未検収の変更をpushへ含める保護を失うため採らなかった（2026年12月17日）。
定時便は常駐が起動するため、含めてよい統合を認める委譲元が起動時にいない。
2026年12月21日に、未pushの統合を載せない条件を置いたところ、同じ日の7時便で取り込みが保留になり、オーケストレーターが`--accepted-head`を認めて別の担当で再開した。
常駐は統合のたびに`develop`へpushする方針なので、処置を終えたWIの統合だけなら含めてよい。
そこで起動入力には条件を渡し、公開担当が取り込みの直前に`check-lane-publication`で範囲を照合する。
この照合はWIのないcommitを数えるだけで拒まないため、0件であることも条件にする。
統合先は公開の30〜45分の間にも進むので、起動時の統合先HEADを固定して渡す案は、取り込みの時点で一致しなくなるため採らなかった。
マージ担当は返された完全OIDを固定し、公開条件を満たしたそのOIDだけを `origin/develop` へpushし、同じOIDのpush CIで確かめる。
release branchは`origin/master`がその先端を含むと確かめてから削除する。

`origin/master`の第一親との差分にstatuslineが含まれる場合は、`statusline-v<version>`タグ、GitHub ReleaseおよびLinux・Windows assetを検収する。
タグはマージコミットの第二親（release branchの先端）を指し、`origin/master`に含まれなければならない。
statuslineの差分がない場合はRelease成果物を検収しない。
ローカルの状態をリリースの成否判定に用いない。

PRマージ、取り込みおよびRelease検収の詳細は、プロジェクトスキル[merge-pr](../../.claude/skills/merge-pr/SKILL.md)を実行時の手順とする。
