"""`再発防止:`の行の先頭に置く対策の種類の語と、その判定。  pyfltr: allow-comment

語の定義元は`agent-basics:bugfix/references/prevention-and-ci.md`「`再発防止:`の行」である。
使い手は、伝言の再発防止の受付（`_atk/loop/cli.py`）と、原因分析の書式の説明（`_plan/structure/constants.py`）である。
"""

import re

ADOPTED_KINDS = ("原因の除去", "入力の制限", "判断の集約", "設計", "自動検出")

NOT_ADOPTED_KINDS = ("非欠陥", "被覆", "所有範囲外", "見送り")

UNRESOLVED_KIND = "引き継ぎ"

_RULE_TEXT_KINDS = ("確認項目", "文書")
"""採る策から外したが、一時の記録だけを再発防止とする報告の判定では今も読む語。 pyfltr: allow-comment"""

PREVENTION_KINDS = (*ADOPTED_KINDS, *NOT_ADOPTED_KINDS, UNRESOLVED_KIND)

# 語の直後を区切りに限り、「設計書」「文書化」のような語の一部の一致を除く。  pyfltr: allow-comment
_KIND_HEAD = re.compile(
    "(?:"
    + "|".join(re.escape(kind) for kind in sorted((*PREVENTION_KINDS, *_RULE_TEXT_KINDS), key=len, reverse=True))
    + r")(?=$|[\s:：、。,（(*_`])"
)
_LEADING_DECORATION = " \t　*_`~"

# 2つ目以降の策の語は、文の区切りの直後に置かれたものだけを数え、要旨の中の語と取り違えない。  pyfltr: allow-comment
_NEXT_KIND = re.compile(r"[。;；][ \t　*_`]*(?=" + _KIND_HEAD.pattern + ")")


def _segments(text: str) -> list[tuple[str, str]] | None:
    body = text.lstrip(_LEADING_DECORATION)
    if (first := _KIND_HEAD.match(body)) is None:
        return None
    kinds = [first, *(_KIND_HEAD.match(body, found.end()) for found in _NEXT_KIND.finditer(body, first.end()))]
    found = [kind for kind in kinds if kind is not None]
    ends = [kind.start() for kind in found[1:]] + [len(body)]
    return [(kind.group(0), body[kind.end() : end]) for kind, end in zip(found, ends, strict=True)]


def temporary_only(text: str) -> bool:
    text = text.replace("確認項目として", "確認項目: ", 1)
    target = r"(?:dir-\d+|directive|判断記録|一時メモ|作業メモ|会話内の約束|暫定指示)"
    action = r"(?:記録|登録|保存|申し送|引き継|残す|残した|伝え|共有|追記)"
    for kind, summary in _segments(text) or ():
        if kind not in (*ADOPTED_KINDS, *_RULE_TEXT_KINDS):
            continue
        for clause in re.split(r"[。、;；\n]", summary):
            plain = re.sub(r"[（(][^（）()]*[）)]", "", clause)
            if re.search(
                target
                + r"[`\s]*(?:を|に|として)?\s*(?:後任に|次の担当に)?\s*"
                + action
                + r"(?:し(?:た|ます|ました)?|する|る|た|った|ぐ|いだ)?[。\s]*$",
                plain,
                re.IGNORECASE,
            ):
                return True
    return False
