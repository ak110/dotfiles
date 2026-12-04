import argparse
import json
import os

from agent_toolkit._common import context_policy, context_usage_record, session_record_paths


def main() -> None:
    parser = argparse.ArgumentParser(description="現在の対話の使用量と区切りの判定を表示する。")
    parser.add_argument("--engine", choices=("claude", "codex"), required=True, help="現在の対話ホスト")
    parser.add_argument("--session-id", required=True, help="現在の対話会話の識別子")
    args = parser.parse_args()
    if not session_record_paths.is_launch_identifier(args.session_id):
        parser.error("会話IDには現在の対話会話の識別子を指定してください。")
    host_id = os.environ.get("CLAUDE_CODE_SESSION_ID" if args.engine == "claude" else "CODEX_THREAD_ID")
    if host_id and host_id != args.session_id:
        parser.error("ホストの現在の会話IDと指定した会話IDが一致しません。")
    usage = context_usage_record.context_usage(args.session_id, args.engine, None)
    due = context_policy.boundary_due(usage.tokens) if usage.tokens is not None else None
    print(json.dumps({"tokens": usage.tokens, "boundary_due": due}))


if __name__ == "__main__":
    main()
