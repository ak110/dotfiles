# 運用機能: Linuxの一時領域

## Linuxの一時ディレクトリのディスク上への移動と経過削除

このホストの`/tmp`はメモリー上のtmpfsであり、エージェントの作業とテストの一時ファイルが標準でそこへ溜まるとメモリーとswapの空きがなくなる。
容量不足による検証の失敗、バックグラウンドタスクとユーザーのsystemdマネージャーの強制終了、`/tmp`に置いたhookのセッション状態ファイルの消失が実際に起きた。
このため`.bashrc`がLinuxで`TMPDIR`をディスク上の`agent-toolkit/tmp`へ向け、`TMPDIR`を読むプログラム（Pythonの`tempfile`、pytest、Node、Rust、Claude Code本体とhook）を個別の設定なしに移す。

ディスク上の一時領域は再起動で空にならないため、tmpfiles.dで7日より古い項目を削除する。
7日はmanaged-tempの自動削除の期限に合わせた値である。

## HOMEを差し替えた隔離の確認

HOMEを差し替えて子プロセスを起動する仕組みは3つあり、遮断する参照先が仕組みごとに違う。
テストは`agent-toolkit/agent_toolkit/_testing/isolation.py`、手動検証は`scripts/atk_sandbox.py`を使う。
どちらも保存先の変数を`agent-toolkit/agent_toolkit/_common/isolated_environment.py`から作る。
旧コミットからの更新検証は`scripts/check_update_dotfiles_environment.py`の`isolated_environment`を使う。
隔離を変える場合は、各仕組みの定義を確かめる。
一時領域が実ホーム配下にあっても実ホームの設定とツール配置を読み書きしないよう、実ホームを探索起点・参照先とする次の3点を考える。

- 祖先探索: 一時領域が実ホーム配下にあると、HOMEを差し替えた子のmiseが祖先の`~/.config/mise/config.toml`を未信頼のプロジェクト設定として読んで終了コード1になる。
  テストと旧コミットからの更新検証は`MISE_CEILING_PATHS`で探索を止める。
  この失敗のため、エージェントは一時領域を実ホーム配下へ置いたテストの失敗を避けようとして`/tmp`を選んでいた
- 親から引き継ぐ`PATH`: 実ホームの`~/.local/bin`や`~/.nvm/...`が残ると、更新処理のランチャー整理が実ホームのツール配置を走査する。
  子の`PATH`から実ホーム配下の要素を除くのは旧コミットからの更新検証だけで、手動検証の`scripts/atk_sandbox.py`は親の`PATH`を引き継ぐ（先頭に検証する`atk`を置くだけ）。
  手動検証で更新処理を動かす時は、親の`PATH`に実ホームの配置が残ることを前提にする
- 配置先を示す環境変数: `NVM_DIR`、`HERDR_INSTALL_DIR`、`NPM_CONFIG_PREFIX`のように実ホームの配置先を指す値は子へ引き継がない
