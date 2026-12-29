# 撤去前の配布設定

`pytools/post_apply_cleanup_test.py`が、未編集の配布設定の削除と編集済み設定の保護を検証するための入力である。
浅いチェックアウトでも実行できるように、撤去前の内容をバイト列のまま保存する。
内容を整形すると撤去表が持つ元の内容と一致しなくなるため、改行や末尾の空白も保持する。
wheelへの混入を避けるため、`pytools/`の外へ配置する。

| フィクスチャ | 取得元のGitオブジェクト |
| --- | --- |
| `ipython_kernel_config.py.txt` | 2026年3月30日「.chezmoirootでソースステートをプロジェクトインフラから分離し、エージェントルールを再編成」、`89ce8990a:.chezmoi-source/dot_ipython/profile_ipy/ipython_kernel_config.py` |
| `screenrc.txt` | 2026年10月7日「Merge pull request #143 from ak110/develop」、`d074bebbe:.chezmoi-source/dot_screenrc` |
| `xonsh_rc.xsh.txt` | 2026年10月7日「Merge pull request #143 from ak110/develop」、`d074bebbe:.chezmoi-source/dot_config/xonsh/rc.xsh` |
| `yapf_style.txt` | 2026年10月7日「Merge pull request #143 from ak110/develop」、`d074bebbe:.chezmoi-source/dot_config/yapf/style` |
| `pypoetry_config.toml.txt` | 2026年10月7日「Merge pull request #143 from ak110/develop」、`d074bebbe:.chezmoi-source/dot_config/pypoetry/config.toml` |
| `rest_client_environment.json.txt` | 2026年10月7日「Merge pull request #143 from ak110/develop」、`d074bebbe:.chezmoi-source/dot_config/rest-client/environment.json`（空ファイル） |
| `ipython_startup_readme.txt` | `13384a343c^:.chezmoi-source/dot_ipython/profile_default/startup/README` |
| `followup-ledger-reviews.txt` | `35d65951ea^:.chezmoi-source/dot_claude/skills/followup-ledger-reviews/SKILL.md` |
