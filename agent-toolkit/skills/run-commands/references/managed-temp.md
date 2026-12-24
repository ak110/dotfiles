# 一時ファイルと作業ディレクトリ（managed-temp）

セッション中の一時ファイル（原稿・JSON引数・検証ログ・引き継ぎ記録）は、リポジトリ作業ツリーや公開`/tmp`直下に散らかさず、セッション固有のmanaged-temp配下へ置く。

## 使い分け

- 既定の一時保存先は環境変数または`atk`が案内するmanaged-temp配下とし、再生成できる作業用には直下に自分専用の空ディレクトリを作り、使用前に`atk run-script work-dir -- <作成した絶対パス>`（別プロセス継続時は`--owner-pid`）を使う。
- 使用中の担当とプロセスがすべて終了したら自作の一時複製と作業領域を回収し、セッションの領域自体は自動掃引に任せる。

## 試行用worktree

1. managed-temp内の未作成パスを選ぶ。
   `atk trial-worktree create <作成先絶対パス> --repo <元worktree> --base <完全OID>`で登録し、IDを控える。
   プロジェクトが作成後の準備を定めていれば、レーンと同じ手順ファイルを`--commands-file`に渡す。
   専用ブランチは`--branch`、消費まで保持する場合は`--hold`を付ける。
2. 依存（`node_modules`・`.venv`など）が要れば、プロジェクトの手順で試行用worktreeの側へ導入する。
   元worktreeの依存はsymlinkなどで共有しない（パッケージマネージャーがリンク越しに書き換え、稼働中の開発環境を壊すため）。
3. 全利用後に`atk trial-worktree finish <ID> --expected-path <作成先>`で回収する。
   `--hold`には`--consumed`、未取り込みの変更も捨ててよいと確認した時だけ`--discard`を付ける。
   誤って捨てた時は、出力の`archive.restore`のコマンドで30日以内に取り出す。
   保持理由があれば解消してやり直し、worktreeと専用ブランチの不在を確かめる。
