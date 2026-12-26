# ruff: noqa: E501

WI_ATTACHMENTS_HELP: dict[str, dict[str, str]] = {
    "atk wi attach": {
        "summary": "保存済みのWIにファイルを添付する",
        "description": (
            "保存済みのWIにファイルを添付する。\n\n"
            "目的: WIの本文とともに参照できるファイルを保存する。\n"
            "利用場面: WIの証拠として画像やログを添えるときと、添付したファイルを作り直したとき。\n"
            "対象と出力: 指定したファイルをprivate-notesに保存し、Gitで同期する。\n"
            "前提: WIは保存済みで、添付はサイズ上限内であること。"
            "テキストに含まれる秘匿値は`[伏せた秘匿値: 名前]`に置き換えて保存する。"
            "画像など文字でないファイルに含まれる時は、保存せずに止まる。"
            "中身の違う同名の添付がある時は、`--replace`を付けると差し替え、付けなければ何も保存せずに止まる。\n"
            "復元・後始末: `atk wi detach`で添付を削除できる。"
            "削除した分は全WIの合計から減り、Gitの履歴には残る。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi attach <WIのファイル名> evidence.png check.txt\n"
            "  atk wi attach --replace <WIのファイル名> evidence.png new.txt\n\n"
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi attachments": {
        "summary": "WIの添付ファイルを一覧表示する",
        "description": (
            "WIの添付ファイルを一覧表示する。\n\n"
            "目的: WIに添付されたファイルの保存場所を確認する。\n"
            "利用場面: 添付を参照するときや、削除する添付の名前を確かめるとき。\n"
            "対象と出力: private-notesを同期し、そのルートからの相対パスを標準出力へ1件1行で表示する。\n"
            "前提: 指定したWIが保存済みであること。\n"
            "復元・後始末: この一覧表示では添付を変更しない。"
        ),
        "epilog": (
            "実行例:\n\n  atk wi attachments <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi detach": {
        "summary": "WIの添付ファイルを削除する",
        "description": (
            "WIの添付ファイルを削除する。\n\n"
            "目的: 指定した添付をWIから取り除く。\n"
            "利用場面: 不要になった添付を削除するとき（作り直したファイルへの差し替えは`atk wi attach --replace`で行う）。\n"
            "対象と出力: 指定した添付をprivate-notesの作業ツリーから削除し、Gitで同期する。\n"
            "前提: WIが保存済みであること。"
            "添付名には相対パスではなくファイル名を指定する。"
            "見つからない添付名が1つでもあれば、どれも削除しない。\n"
            "復元・後始末: 削除前のファイルはGitの履歴から取得できる。"
            "削除した分は全WIの合計から減る。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi detach <WIのファイル名> evidence.png check.txt\n\n"
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only\n"
            "  atk wi attachments <WIのファイル名>"
        ),
    },
}
