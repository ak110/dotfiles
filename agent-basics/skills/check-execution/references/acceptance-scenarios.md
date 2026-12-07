# 検証資源の分離と起動単位の例

例えばWindowsで描画を非表示のデスクトップ（desktop）へ逃がしても、同じウィンドウステーション（window station）に属するクリップボードとキーボード・マウスの入力は共有されたままである。

例えばsystemd unitでは、本番と同じunitの設定を`systemd-run --user`の一時unitへ渡すと、起動単位の振る舞いを再現できる。
