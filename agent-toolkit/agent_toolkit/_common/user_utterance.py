CORRECTION_GUIDANCE = (
    "是正（不足・誤り・疑いの指摘）なら、直す前に`agent-basics:bugfix`で原因を調べ、再発防止まで決めてから返事を書く"
    "（`agent-toolkit:atk-mode`「発話を受けた最初の応答」）。"
)
ROLE = "user-reply"


def _launch(utterance: str, name: str, *, claim_uwi: bool = False) -> str:
    """読む案内では、受け手が手順を開かずにほかの仕事の合間に答えたため、起動のコマンドを渡す。
    pyfltr: allow-comment(判断の理由)
    """
    label = f"{ROLE}-{name.removesuffix('.md')}"
    claim = f"`atk wi start-processing {name}`に成功した時だけ、" if claim_uwi else ""
    recovery = f"起動を断られたら`atk wi return-to-inbox {name}`で戻してください。" if claim_uwi else ""
    return (
        "すぐ答えられる質問と、補足・認可・好みの回答には、そのまま応えてください。"
        "調査が要る発話（是正と、原因・仕組み・案の比較などの問い・提案）だけ、次の手順で調査も返事も専用の担当に任せてください。"
        f"`atk agents list`で`{label}`が動作中なら、起動せず`atk agents send-message`で追加の投稿を伝えてください。"
        f"動作中でなければ、{claim}次のコマンドで起こしてください: "
        f"`atk agents start --role {ROLE} --param 発話='{utterance}' --label {label}"
        f" --claude-quota-override 'ユーザーが返事を待っている'`。{recovery}"
    )


def launch_for_uwi(filename: str) -> str:
    return _launch(f"UWI {filename}", filename, claim_uwi=True)


def launch_for_wi(filename: str | None = None) -> str:
    return _launch(f"WI {filename or '<ファイル名>'}", filename or "<ファイル名から.mdを除いた名前>")


def launch_for_message(ident: str) -> str:
    """担当の名前は32文字までのため、伝言のIDのうち時刻の部分だけを使う。
    pyfltr: allow-comment(判断の理由)
    """
    return _launch(f"伝言 {ident}", ident.removeprefix("msg-").partition("-")[0])
