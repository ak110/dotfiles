# 監査記録: Git識別子と履歴

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/skills/commit-changes/SKILL.md：読み手ごとの識別子：2026年9月14日

2026年9月14日、Git 2.43.0で実際に動かして確かめた。
公式`git-rev-parse`文書は`--short=<length>`を、少なくとも指定長を持つ一意な接頭辞と定める。
`core.abbrev`を設定していない対象HEADでは`git rev-parse --short HEAD`が9文字、`git rev-parse --short=7 HEAD`が7文字を返した。
再検証は`git config --get core.abbrev`の設定有無を記録し、同じHEADに対する`git rev-parse --short HEAD`と`git rev-parse --short=7 HEAD`の文字数を比較し、後者が7文字以上で一意に解決できることを確認する。

## agent-toolkit/skills/commit-changes/SKILL.md：読み手ごとの識別子：2026年9月20日

2026年9月20日、Git 2.43.0で`git rev-parse --short=7 HEAD HEAD~1`が`fatal: Needed a single revision`を書いて終了コード128になることを確認した。
再検証は、1件と2件のrevisionを渡した時の終了状態を比べる。

## agent-toolkit/skills/commit-changes/SKILL.md：fixupの実行上の制約：2026年10月18日

Git 2.34.1と2.47.3で、当時の`compare_history_test.py`（commit `771933f6c`）の隔離履歴に対する20件のテストが成功した。
Git 2.34.1はCIと同じUbuntuの`git_2.34.1-1ubuntu1_amd64.deb`を一時領域へ展開して使用し、SHA-256は`0a0bd5c85eafb688025d68e69f49919591b22abf8b7d608d7e64307714d361ca`だった。
`rebase.updateRefs=true`と別branchを置いた。
文書と同じ`GIT_SEQUENCE_EDITOR=:`、`-c rebase.updateRefs=false rebase -i --autosquash`でfixupを統合した。
最終treeと別branchのOIDが保持され、制御件名が消失した。
Git 2.47.3で局所設定のfalseだけを除いた対照は、別branchのOID保持のテストで失敗した。
履歴検収は空白・path・mode・type・binary・曖昧な対応を区別し、統合後の対応表を公開記録操作へ渡した。

再検証では上記debを展開した`usr/bin`をPATHの先頭、`usr/lib/git-core`を`GIT_EXEC_PATH`へ設定し、`git --version`を確認して当時の20件を実行する。
現行の`compare_history_rewrites_test.py`では、`test_autosquash_cli_validates_invariants_and_many_to_one_mapping`が別branchのOID・最終tree・制御件名を確かめる。
新しいGitでは通常のPATHで同じテストを実行し、参照更新機能が有効な環境でも局所指定が保護することを確認する。
サブモジュールの作業状態を保持する局所設定は同じautosquashへ併用でき、履歴比較はGit 2.38以降だけの`patch-id --verbatim`を呼び出さない。

## agent-toolkit/skills/commit-changes/SKILL.md：操作前後の確認：2026年10月18日

Git 2.34.1での検証担当の記録によると、`agent-toolkit/agent_toolkit/_atk/submodule_state_test.py`の15件が成功した。
GitはCIと同じUbuntuのdebを一時領域へ展開して使用した。
親の履歴内でgitlinkが異なる隔離fixtureへ再帰trueとfalseを与え、autosquash・通常rebase・keep reset・switch・checkout・restoreを比較した。
再帰trueでは子の作業状態が変わり、呼び出し限りの`-c submodule.recurse=false`では子のHEAD・branch・作業内容を保持した。
比較した値はHEAD・symbolic-ref・porcelain・追跡ファイルの内容・未追跡のレビュー内容である。
autosquashは基点への切替を確実にするため`--force-rebase`を併用した。
局所falseを指定した後も、永続設定の`submodule.recurse=true`を保持した。
同じ実Gitのテストで、private-notes同期のrebaseとkeep reset、laneの準備時のdetached worktreeからbranchへの接続も、子の作業状態を保持した。

再検証ではGit 2.34.1を展開した`usr/bin`をPATHの先頭、`usr/lib/git-core`を`GIT_EXEC_PATH`へ設定し、`git --version`でバージョンを確認して上記のpytestを実行する。
再帰設定だけを変えた対照の結果と、子の5種類の観測値を確認する。
