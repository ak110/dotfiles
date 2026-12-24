# 互換起動スクリプト: 個人用PostToolUseの登録を撤去した後も、撤去前の設定を読み込んで稼働中のセッションが
# このパスを起動するため、何もせず正常終了する。
# 撤去条件: 撤去前の設定を読み込んだWindowsのセッションが全て終了したことを確認できた後に削除する。
# pyfltr: allow-comment(判断の理由)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

exit 0
