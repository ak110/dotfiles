# 運用機能: Claude Code plugin cache

## Claude Code plugin cacheの旧版削除

UACの管理者承認モードのWindowsで昇格したプロセスから実行した回は、管理サービスの起動確認と公開を省いて成功記録も残さず、次の非昇格の実行で行う（[design-windows-permissions.md](design-windows-permissions.md)）。

Claude Codeは`plugin install`と`plugin update`で`~/.claude/plugins/cache/<marketplace>/<name>/<version>/`を新設するだけで、古いバージョンのキャッシュを削除しない。
`claude plugin`にもキャッシュ整理のサブコマンドは無く、2026年9月26日のeuryaleではagent-toolkitだけで75のバージョン（約3.9GB）が残っていた。

- 対象は`~/.claude/plugins/installed_plugins.json`に載っているmarketplaceとpluginの組に限る。
  導入時刻が新しい3件と、`installPath`に登録されている導入先は削除候補から外す。
  登録済みの導入先は直近3件に入っていなくても残す。
- 導入時刻は各バージョンの`.claude-plugin/plugin.json`のmtimeで比べ、取得できないときはバージョンごとのキャッシュディレクトリのmtimeを使う。
  新しいバージョンに切り替わってからの経過日数は削除の条件にしない。
- 自ユーザーのプロセスの作業ディレクトリ、実行ファイル、コマンドライン、環境変数などが候補のキャッシュを直接指す間は、そのキャッシュを残す。
  初めて削除候補と判定したときに稼働中だったClaude Codeプロセスも保持者として記録し、そのいずれかが稼働中なら残す。
  後から起動したプロセスは保持者記録に追加しないが、キャッシュを直接参照していれば残す。
  Claude Codeプロセスの参照先や保持者記録を確認できない場合も残す。
  保持したキャッシュと理由は`update-dotfiles logs`で確認できる。
  参照が終わった後の通常更新で再判定する。
- 現在のバージョンの必須ファイルが欠けた場合の再導入は通常整理とは別に判定する。
  導入先を直接参照するプロセスがある場合や、起動時刻を問わずClaude Codeセッションが稼働中の場合などは、再導入を延期する。
  欠落ファイル、保持した導入先、再開の操作は警告に示す。
- 本工程は`installPath`の更新後に判定するため、「Claude Code pluginのインストール」工程の直後に置く。
- `~/.codex/plugins/cache`は対象外とする。
  Codexは[別の参照判定](design-hosts-plugin-lifecycle.md#codexのlocal-plugin導入)に従い、Codex pluginの導入処理で古いバージョンのキャッシュを整理する。
- シンボリックリンクとディレクトリジャンクションは辿らず削除しない。
