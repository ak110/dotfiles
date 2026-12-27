CORRECTION_GUIDANCE = (
    "是正（不足・誤り・疑いの指摘）なら、直す前に`agent-basics:bugfix`で原因を調べ、再発防止まで決めてから返事を書く"
    "（`agent-toolkit:atk-mode`「発話を受けた最初の応答」）。"
)
ROLE = "user-reply"


def _launch(utterance: str, name: str) -> str:
    """読む案内では、受け手が手順を開かずにほかの仕事の合間に答えたため、起動のコマンドを渡す。
    pyfltr: allow-comment(判断の理由)
    """
    label = f"{ROLE}-{name.removesuffix('.md')}"
    return (
        "答えるのに調査が要る発話（是正と、原因・仕組み・案の比較などの問い・提案）なら、"
        "自分で調べず返事も書かずに、専用の担当を起こす: "
        f"`atk agents start --role {ROLE} --param 発話='{utterance}' --label {label}"
        " --claude-quota-override 'ユーザーが返事を待っている'`"
        f"（同じ`{label}`の担当が`atk agents list`で動作中なら、起動せず、"
        "投稿が増えたことを`atk agents send-message`で伝える）。"
        "すぐ答えられる質問と、補足・認可・好みの回答には、そのまま応える。"
    )


def launch_for_uwi(filename: str) -> str:
    return _launch(f"UWI {filename}", filename)


def launch_for_wi(filename: str | None = None) -> str:
    return _launch(f"WI {filename or '<ファイル名>'}", filename or "<ファイル名から.mdを除いた名前>")


def launch_for_message(ident: str) -> str:
    """担当の名前は32文字までのため、伝言のIDのうち時刻の部分だけを使う。
    pyfltr: allow-comment(判断の理由)
    """
    return _launch(f"伝言 {ident}", ident.removeprefix("msg-").partition("-")[0])
