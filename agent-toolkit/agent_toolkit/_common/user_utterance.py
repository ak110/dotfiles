"""ユーザーの発話が届いたことを知らせる文に共通の案内。  pyfltr: allow-comment"""

CORRECTION_GUIDANCE = (
    "是正（不足・誤り・疑いの指摘）なら、直す前に`agent-basics:bugfix`で原因を調べ、再発防止まで決めてから返事を書く"
    "（`agent-toolkit:atk-mode`「発話を受けた最初の応答」）。"
)
"""届く経路によらず使う。経路ごとに文を書くと、直した時に一部の経路だけが古いまま残る。  pyfltr: allow-comment"""
