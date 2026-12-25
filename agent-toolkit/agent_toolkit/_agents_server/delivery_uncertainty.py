from __future__ import annotations

DEFAULT_KILL_TIMEOUT = 270.0
DEFAULT_SEND_MESSAGE_TIMEOUT = 270.0


def send_message_uncertain_action(delivery_id: str | None = None, session_id: str | None = None) -> str:
    target = session_id or "<session_id>"
    if delivery_id:
        show_cmd = f"`atk agents show {target} --delivery-id {delivery_id}`"
        return (
            f"応答が再開したら{show_cmd}で配送結果"
            "（`accepted`・`not_delivered`・`reserved`・`unconfirmed`）を確かめてください。"
            "届いていなければ（`not_delivered`）、同じ宛先・本文に"
            f"`--delivery-id {delivery_id}`を付けて`atk agents send-message`を出し直してください"
            "（同じ配送IDなら、届いていた場合も二重には配送されません）。"
            "手順は`agent-toolkit:delegate/references/wait.md`「追送の配送が未確定の場合」を参照してください。"
        )
    return (
        "同じ本文をすぐに再送せず、`atk agents show`で対象の状態を、必要に応じて`atk agents wait`で結果を確認する。"
        "未配送と確かめられた場合だけ`atk agents send-message`を再送する"
    )
