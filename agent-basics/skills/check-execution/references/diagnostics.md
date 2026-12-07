# 検証ツールの出力仕様

## ツール別の出力例

pytestの`skip`・`skipif`・`xfail(run=False)`、Playwrightの`test.skip`による不実行と、指定した対象からの収集0件も含む。
通常の`xfail`は実行したうえで失敗を期待する指定であり、不実行から除く。

pyfltrの`commands_summary.needs_action.warning`は、コマンドの実行結果の状態を数えた値であり、個々の診断の警告件数とは違う。
この値が0でも、診断本文に変更行への指摘がある場合がある。
